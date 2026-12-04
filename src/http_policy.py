"""Outbound HTTP policy for fetching third-party URLs.

Feed entries, newsletter links and captured URLs are chosen by other people,
so a fetch must not reach the host's own network: loopback, private ranges,
link-local (cloud metadata), Railway's private IPv6 network, and so on.

The check runs where the TCP connection is opened, on the address actually
connected to. That covers every redirect hop and closes the DNS-rebinding
gap a resolve-then-fetch check leaves. Response bodies are capped.

Use :func:`make_client` for the client and :func:`get_limited` to read.
"""

import ipaddress
import logging
import socket
import time
from contextlib import contextmanager
from typing import Iterator, Optional

import httpcore
import httpx

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; PersonalCurator/1.0)"
MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class ResponseTooLarge(httpx.HTTPError):
    """Body exceeded the cap; caught by callers' ``except httpx.HTTPError``."""


def is_public_address(ip: ipaddress._BaseAddress) -> bool:
    """True if ``ip`` is a globally routable unicast address."""
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None:
            return is_public_address(mapped)
        if ip.teredo is not None:
            return False
    return ip.is_global and not ip.is_multicast


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for *_, sockaddr in infos:
        addr = sockaddr[0].split("%", 1)[0]  # drop an IPv6 zone id
        if addr not in seen:
            seen.append(addr)
    return seen


class PublicOnlyBackend(httpcore.NetworkBackend):
    """Network backend that only connects to public addresses.

    The host is resolved here and the connection is made to the vetted IP
    itself, so DNS cannot change the answer between check and connect. TLS
    still verifies against the original host name (httpcore passes it to
    ``start_tls`` separately).
    """

    def __init__(self, resolver=_resolve, inner: Optional[httpcore.NetworkBackend] = None):
        self._resolve = resolver
        self._inner = inner or httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addresses = self._resolve(host, port)
        except OSError as e:
            raise httpcore.ConnectError(f"could not resolve {host}: {e}") from e
        if not addresses:
            raise httpcore.ConnectError(f"could not resolve {host}")
        blocked = [a for a in addresses if not is_public_address(ipaddress.ip_address(a))]
        if blocked:
            # Any non-public answer blocks the host: mixing in a public
            # address is a classic way around a "first address" check.
            logger.warning(f"Blocked outbound fetch to {host}:{port} (resolves to {blocked[0]})")
            raise httpcore.ConnectError(f"blocked non-public destination {host} ({blocked[0]})")
        # One deadline for the whole connect, shared out across addresses so
        # a dead first address (often IPv6) still leaves time for the next.
        deadline = None if timeout is None else time.monotonic() + timeout
        last: Optional[Exception] = None
        for i, addr in enumerate(addresses):
            attempt_timeout = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                attempt_timeout = remaining / (len(addresses) - i)
            try:
                return self._inner.connect_tcp(
                    addr, port, timeout=attempt_timeout,
                    local_address=local_address, socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        raise last or httpcore.ConnectTimeout(f"timed out connecting to {host}")

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("unix sockets are not allowed")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def make_client(timeout: float = 30.0, backend: Optional[httpcore.NetworkBackend] = None) -> httpx.Client:
    """httpx client for untrusted URLs: public destinations only. Redirects
    are not followed by httpx (it would read every intermediate body, outside
    any cap); use :func:`get_limited` / :func:`resolve_final_url`.
    Environment proxies are ignored (an explicit transport disables them),
    so nothing bypasses the backend."""
    transport = httpx.HTTPTransport()
    # httpx exposes no network_backend option; httpcore's pool reads this
    # attribute for every new connection. Fail closed if a dependency upgrade
    # moves it (versions pinned in requirements.txt; tests/test_http_policy.py
    # exercises the hook against a real socket).
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        raise RuntimeError("httpx/httpcore internals changed: cannot install the outbound policy")
    pool._network_backend = backend or PublicOnlyBackend()
    return httpx.Client(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )


@contextmanager
def _open(client: httpx.Client, method: str, url: str) -> Iterator[httpx.Response]:
    """Stream the final response after following up to MAX_REDIRECTS hops.
    Intermediate responses are closed unread."""
    request = client.build_request(method, url)
    for _ in range(MAX_REDIRECTS + 1):
        response = client.send(request, stream=True, follow_redirects=False)
        next_request = response.next_request if response.is_redirect else None
        if next_request is None:
            try:
                yield response
            finally:
                response.close()
            return
        response.close()
        request = next_request
    raise httpx.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects: {url}", request=request)


def get_limited(
    client: httpx.Client, url: str, max_bytes: int = MAX_RESPONSE_BYTES, method: str = "GET",
) -> httpx.Response:
    """Fetch ``url`` (following redirects) and read at most ``max_bytes`` of
    (decoded) body. ``response.url`` is the final URL.

    Raises:
        ResponseTooLarge: the body is larger than ``max_bytes``.
        httpx.HTTPError: anything else httpx raises (TooManyRedirects too).
    """
    with _open(client, method, url) as response:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise ResponseTooLarge(f"{url}: {declared} bytes exceeds {max_bytes}")
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise ResponseTooLarge(f"{url}: body exceeds {max_bytes} bytes")
        # What Response.read() would have stored; lets .text/.content work
        # after the stream is closed.
        response._content = bytes(body)
    return response


def resolve_final_url(client: httpx.Client, url: str) -> str:
    """Final URL after redirects, without reading any body."""
    try:
        with _open(client, "HEAD", url) as response:
            return str(response.url)
    except httpx.HTTPError:
        with _open(client, "GET", url) as response:  # some hosts reject HEAD
            return str(response.url)
