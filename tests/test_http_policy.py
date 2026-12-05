"""Outbound fetch policy: public destinations only, every hop, bounded bodies."""

import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import httpcore
import httpx
import pytest

from src import http_policy
from src.http_policy import (
    PublicOnlyBackend,
    ResponseTooLarge,
    get_limited,
    is_public_address,
    make_client,
    resolve_final_url,
)


@pytest.mark.parametrize("addr", [
    "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254",
    "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255",
    "::1", "::", "fd12:3456::1", "fe80::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "2002:7f00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
])
def test_non_public_addresses(addr):
    assert not is_public_address(ipaddress.ip_address(addr))


@pytest.mark.parametrize("addr", ["93.184.216.34", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses(addr):
    assert is_public_address(ipaddress.ip_address(addr))


class TestBackend:
    def _backend(self, answers):
        inner = MagicMock()
        return PublicOnlyBackend(resolver=lambda host, port: answers[host], inner=inner), inner

    def test_connects_to_vetted_ip_not_hostname(self):
        b, inner = self._backend({"example.com": ["93.184.216.34"]})
        b.connect_tcp("example.com", 443, timeout=5)
        assert inner.connect_tcp.call_args.args[:2] == ("93.184.216.34", 443)

    def test_blocks_private_answer(self):
        b, inner = self._backend({"evil.test": ["169.254.169.254"]})
        with pytest.raises(httpcore.ConnectError, match="blocked"):
            b.connect_tcp("evil.test", 80)
        inner.connect_tcp.assert_not_called()

    def test_blocks_mixed_answers(self):
        b, inner = self._backend({"mixed.test": ["93.184.216.34", "10.0.0.1"]})
        with pytest.raises(httpcore.ConnectError):
            b.connect_tcp("mixed.test", 80)
        inner.connect_tcp.assert_not_called()

    def test_blocks_ip_literal(self):
        with pytest.raises(httpcore.ConnectError, match="blocked"):
            PublicOnlyBackend().connect_tcp("127.0.0.1", 80)

    def test_falls_back_to_next_public_address(self):
        b, inner = self._backend({"two.test": ["93.184.216.34", "93.184.216.35"]})
        stream = object()
        inner.connect_tcp.side_effect = [httpcore.ConnectError("refused"), stream]
        assert b.connect_tcp("two.test", 80) is stream

    def test_connect_timeout_falls_back_to_next_address(self):
        b, inner = self._backend({"v6first.test": ["2606:4700::1", "93.184.216.34"]})
        stream = object()
        inner.connect_tcp.side_effect = [httpcore.ConnectTimeout("v6 dead"), stream]
        assert b.connect_tcp("v6first.test", 443, timeout=10) is stream
        first, second = inner.connect_tcp.call_args_list
        # the deadline is shared: the first address gets half, not all of it
        assert first.kwargs["timeout"] == pytest.approx(5, abs=0.5)
        assert second.kwargs["timeout"] <= 10

    def test_all_addresses_time_out(self):
        b, inner = self._backend({"dead.test": ["93.184.216.34", "93.184.216.35"]})
        inner.connect_tcp.side_effect = httpcore.ConnectTimeout("dead")
        with pytest.raises(httpcore.ConnectTimeout):
            b.connect_tcp("dead.test", 443, timeout=1)

    def test_unresolvable(self):
        def boom(host, port):
            raise OSError("nxdomain")
        with pytest.raises(httpcore.ConnectError, match="resolve"):
            PublicOnlyBackend(resolver=boom).connect_tcp("nope.test", 80)

    def test_unix_socket_refused(self):
        with pytest.raises(httpcore.ConnectError):
            PublicOnlyBackend().connect_unix_socket("/var/run/docker.sock")


# ------------------------------------------------- against a real local server

BIG = b"x" * 4096


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.do_GET(body=False)

    def do_GET(self, body=True):
        port = self.server.server_address[1]
        routes = {
            "/ok": (200, {"Content-Type": "text/html"}, b"<title>hi</title>"),
            "/big": (200, {}, BIG),
            "/to-internal": (302, {"Location": f"http://internal.test:{port}/ok"}, b""),
            "/to-ok": (302, {"Location": f"http://public.test:{port}/ok"}, b""),
            "/fat-redirect": (302, {"Location": f"http://public.test:{port}/ok"}, BIG),
            "/loop": (302, {"Location": f"http://public.test:{port}/loop"}, b""),
        }
        if self.path == "/chunked-big":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if body:
                for _ in range(4):
                    self.wfile.write(b"400\r\n" + b"y" * 1024 + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            return
        status, headers, payload = routes.get(self.path, (404, {}, b""))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if body:
            self.wfile.write(payload)


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def client(monkeypatch):
    """Real make_client(); "public.test" → 127.0.0.1 is treated as public,
    "internal.test" → 127.0.0.2 stays private."""
    monkeypatch.setattr(
        http_policy, "is_public_address", lambda ip: str(ip) == "127.0.0.1",
    )
    backend = PublicOnlyBackend(resolver=lambda host, port: {
        "public.test": ["127.0.0.1"], "internal.test": ["127.0.0.2"],
    }.get(host, [host]))
    c = make_client(timeout=5, backend=backend)
    yield c
    c.close()


def test_default_client_blocks_loopback(server):
    with make_client(timeout=5) as c:
        with pytest.raises(httpx.ConnectError, match="blocked"):
            c.get(f"http://127.0.0.1:{server}/ok")


def test_default_client_ignores_env_proxy(server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    with make_client(timeout=5) as c:
        with pytest.raises(httpx.ConnectError, match="127.0.0.1"):
            c.get(f"http://127.0.0.1:{server}/ok")


def test_allowed_fetch(client, server):
    r = get_limited(client, f"http://public.test:{server}/ok")
    assert r.status_code == 200 and "hi" in r.text


def test_redirect_hop_to_private_blocked(client, server):
    with pytest.raises(httpx.ConnectError, match="internal.test"):
        get_limited(client, f"http://public.test:{server}/to-internal")


def test_redirect_hop_to_public_followed(client, server):
    r = get_limited(client, f"http://public.test:{server}/to-ok")
    assert str(r.url).endswith("/ok") and "hi" in r.text


def test_size_cap_by_content_length(client, server):
    with pytest.raises(ResponseTooLarge):
        get_limited(client, f"http://public.test:{server}/big", max_bytes=1000)


def test_size_cap_while_streaming(client, server):
    with pytest.raises(ResponseTooLarge):
        get_limited(client, f"http://public.test:{server}/chunked-big", max_bytes=1000)


def test_size_cap_is_httpx_error(client, server):
    with pytest.raises(httpx.HTTPError):
        get_limited(client, f"http://public.test:{server}/big", max_bytes=10)


def test_resolve_final_url(client, server):
    assert resolve_final_url(client, f"http://public.test:{server}/to-ok").endswith("/ok")
    with pytest.raises(httpx.ConnectError):
        resolve_final_url(client, f"http://public.test:{server}/to-internal")


def test_redirect_bodies_are_never_read(client, server, monkeypatch):
    read_statuses = []
    real_iter = httpx.Response.iter_bytes

    def spy(self, *a, **kw):
        read_statuses.append(self.status_code)
        return real_iter(self, *a, **kw)
    monkeypatch.setattr(httpx.Response, "iter_bytes", spy)
    monkeypatch.setattr(httpx.Response, "read", lambda self: pytest.fail(f"read() on {self.status_code}"))

    r = get_limited(client, f"http://public.test:{server}/fat-redirect", max_bytes=1000)
    assert "hi" in r.text and read_statuses == [200]
    assert resolve_final_url(client, f"http://public.test:{server}/fat-redirect").endswith("/ok")
    assert read_statuses == [200]


def test_redirect_limit(client, server):
    with pytest.raises(httpx.TooManyRedirects):
        get_limited(client, f"http://public.test:{server}/loop")


def test_make_client_fails_closed_without_pool_hook(monkeypatch):
    class NoPool:
        pass
    monkeypatch.setattr(http_policy.httpx, "HTTPTransport", NoPool)
    with pytest.raises(RuntimeError, match="internals"):
        make_client()
