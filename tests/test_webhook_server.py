"""Tests for the webhook + redirect server."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from tornado.httpclient import HTTPClientError
from tornado.testing import AsyncHTTPTestCase

from src.webhook_server import SECRET_HEADER, make_app, redirect_item_id, redirect_url, webhook_secret


class TestRedirectUrl:
    def test_none_without_base(self):
        assert redirect_url(None, "42") is None
        assert redirect_url("", "42") is None

    def test_builds_link(self):
        assert redirect_url("https://app.up.railway.app/", "42") == "https://app.up.railway.app/r/42"


class RedirectServerTest(AsyncHTTPTestCase):
    def get_app(self):
        self.application = MagicMock()
        self.application.update_queue = MagicMock()
        self.application.update_queue.put = AsyncMock()
        self.resolve = AsyncMock(side_effect=lambda item_id: {
            "42": "https://x.com/a/status/42",
        }.get(item_id))
        return make_app(self.application, "s3cret", self.resolve)

    def test_redirects_known_item(self):
        resp = self.fetch("/r/42", follow_redirects=False)
        assert resp.code == 302
        assert resp.headers["Location"] == "https://x.com/a/status/42"
        assert resp.headers["Cache-Control"] == "no-store"
        self.resolve.assert_awaited_once_with("42")

    def test_unknown_item_404(self):
        resp = self.fetch("/r/nope", follow_redirects=False)
        assert resp.code == 404

    def test_resolver_error_404(self):
        self.resolve.side_effect = RuntimeError("db down")
        resp = self.fetch("/r/42", follow_redirects=False)
        assert resp.code == 404

    def test_health(self):
        assert self.fetch("/health").code == 200

    def _post(self, body, secret="s3cret", path="/telegram"):
        headers = {SECRET_HEADER: secret} if secret is not None else {}
        return self.fetch(path, method="POST", body=body, headers=headers)

    def test_webhook_rejects_bad_json(self):
        resp = self._post("not json")
        assert resp.code == 400

    def test_duplicate_update_id_enqueued_once(self):
        from unittest.mock import patch as _patch
        fake_update = MagicMock(update_id=7)
        with _patch("src.webhook_server.Update.de_json", return_value=fake_update):
            body = json.dumps({"update_id": 7})
            r1 = self._post(body)
            r2 = self._post(body)
        assert r1.code == 200 and r2.code == 200
        assert self.application.update_queue.put.await_count == 1

    def test_webhook_wrong_path_404(self):
        resp = self._post("{}", path="/other")
        assert resp.code == 404

    def test_webhook_missing_secret_403_before_parsing(self):
        from unittest.mock import patch as _patch
        with _patch("src.webhook_server.Update.de_json") as de_json:
            resp = self._post(json.dumps({"update_id": 1}), secret=None)
        assert resp.code == 403
        de_json.assert_not_called()
        self.application.update_queue.put.assert_not_awaited()

    def test_webhook_wrong_secret_403(self):
        resp = self._post(json.dumps({"update_id": 1}), secret="nope")
        assert resp.code == 403
        self.application.update_queue.put.assert_not_awaited()

    def test_old_token_path_gone(self):
        resp = self._post("{}", path="/fake:token")
        assert resp.code == 404


class TestWebhookSecret:
    def test_valid_for_telegram(self):
        import re
        s = webhook_secret("123:ABC")
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,256}", s)

    def test_stable_and_token_bound(self):
        assert webhook_secret("123:ABC") == webhook_secret("123:ABC")
        assert webhook_secret("123:ABC") != webhook_secret("123:ABD")
        assert "ABC" not in webhook_secret("123:ABC")

    def test_make_app_rejects_empty_secret(self):
        with pytest.raises(ValueError):
            make_app(MagicMock(), "", AsyncMock())


class TestRedirectItemId:
    BASE = "https://app.up.railway.app/"

    def test_reverses_redirect_url(self):
        assert redirect_item_id(self.BASE, redirect_url(self.BASE, "blog_1")) == "blog_1"
        assert redirect_item_id(self.BASE, "http://APP.up.railway.app/r/42?x=1") == "42"
        assert redirect_item_id(self.BASE, "https://app.up.railway.app:443/r/42/") == "42"
        assert redirect_item_id("https://e.com:8443/bot/", "https://e.com:8443/bot/r/42") == "42"
        assert redirect_item_id("https://e.com:8443", "https://e.com/r/42") is None
        assert redirect_item_id("https://e.com", "https://e.com:80/r/42") is None
        assert redirect_item_id("https://e.com", "http://e.com:80/r/42") == "42"
        assert redirect_item_id(self.BASE, "https://app.up.railway.app:bad/r/42") is None

    def test_other_urls(self):
        for url in ("https://e.com/r/42", "https://app.up.railway.app/health",
                    "https://app.up.railway.app/r/", "https://app.up.railway.app/r/a/b"):
            assert redirect_item_id(self.BASE, url) is None
        assert redirect_item_id(None, "https://app.up.railway.app/r/42") is None
