"""HTTP server for production: Telegram webhook + click-tracking redirects.

Replaces python-telegram-bot's built-in webhook server so the same port can
also serve ``/r/<item_id>`` links. Opening such a link records an "open"
signal for the item and redirects to the real URL.
"""

import hashlib
import hmac
import json
import logging
from collections import OrderedDict
from typing import Awaitable, Callable, Optional
from urllib.parse import unquote, urlparse

import tornado.web
from telegram import Update
from telegram.ext import Application

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/telegram"
"""Fixed, non-secret path for Telegram updates."""

SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def webhook_secret(bot_token: str) -> str:
    """Telegram ``secret_token`` derived from the bot token.

    Derived rather than configured so deploys need no extra env var; it
    reveals nothing about the token (one-way) and changes when the token is
    rotated. 64 hex chars fits Telegram's 1-256 ``[A-Za-z0-9_-]`` limit.
    """
    return hmac.new(bot_token.encode(), b"telegram-webhook-secret", hashlib.sha256).hexdigest()


ResolveFn = Callable[[str], Awaitable[Optional[str]]]
"""async (item_id) -> destination URL or None; also records the open."""


class RecentIds:
    """Bounded set of recently seen update_ids (Telegram retries on timeouts)."""

    def __init__(self, size: int = 2000):
        self.size = size
        self._seen: OrderedDict[int, None] = OrderedDict()

    def add(self, update_id: int) -> bool:
        """Record ``update_id``; False if it was already present."""
        if update_id in self._seen:
            return False
        self._seen[update_id] = None
        while len(self._seen) > self.size:
            self._seen.popitem(last=False)
        return True


class _UpdateHandler(tornado.web.RequestHandler):
    # Named ptb_app: tornado's RequestHandler already owns ``application``.
    def initialize(self, ptb_app: Application, recent: RecentIds, secret: str) -> None:
        self.ptb_app = ptb_app
        self.recent = recent
        self.secret = secret

    async def post(self) -> None:
        # Checked before the body is parsed: only Telegram knows the secret.
        given = self.request.headers.get(SECRET_HEADER, "")
        if not hmac.compare_digest(given.encode(), self.secret.encode()):
            self.set_status(403)
            return
        try:
            data = json.loads(self.request.body)
        except json.JSONDecodeError:
            self.set_status(400)
            return
        update = Update.de_json(data, self.ptb_app.bot)
        if update is None:
            self.set_status(400)
            return
        if not self.recent.add(update.update_id):
            logger.debug(f"Duplicate update {update.update_id} ignored")
            self.set_status(200)
            return
        await self.ptb_app.update_queue.put(update)
        self.set_status(200)


class _RedirectHandler(tornado.web.RequestHandler):
    def initialize(self, resolve: ResolveFn) -> None:
        self.resolve = resolve

    async def get(self, item_id: str) -> None:
        if not item_id or len(item_id) > 128:
            self.set_status(404)
            return
        try:
            url = await self.resolve(item_id)
        except Exception as e:  # never let tracking break the link
            logger.warning(f"Redirect resolve failed for {item_id}: {e}")
            url = None
        if not url:
            self.set_status(404)
            self.write("Unknown item")
            return
        self.set_header("Cache-Control", "no-store")
        self.redirect(url, status=302)


class _HealthHandler(tornado.web.RequestHandler):
    def get(self) -> None:
        self.write("ok")


def make_app(application: Application, secret: str, resolve: ResolveFn) -> tornado.web.Application:
    """Build the tornado app. Telegram updates must carry ``secret`` in the
    ``X-Telegram-Bot-Api-Secret-Token`` header."""
    if not secret:
        raise ValueError("webhook secret must be non-empty")
    return tornado.web.Application([
        (WEBHOOK_PATH, _UpdateHandler, {"ptb_app": application, "recent": RecentIds(), "secret": secret}),
        (r"/r/([^/]+)", _RedirectHandler, {"resolve": resolve}),
        (r"/health", _HealthHandler),
    ])


def redirect_url(base_url: Optional[str], item_id: str) -> Optional[str]:
    """Tracking link for an item, or None when tracking is not configured."""
    if not base_url:
        return None
    return f"{base_url.rstrip('/')}/r/{item_id}"


def redirect_item_id(base_url: Optional[str], url: str) -> Optional[str]:
    """Item id of one of our own tracking links (``redirect_url`` reversed),
    or None for any other URL. Scheme, default port and a trailing slash are
    ignored: copies vary."""
    if not base_url:
        return None

    def _host(parsed) -> tuple:
        default = {"http": 80, "https": 443}.get(parsed.scheme)
        return parsed.hostname, None if parsed.port == default else parsed.port

    try:
        base, given = urlparse(base_url.rstrip("/")), urlparse(url)
        same_host = _host(base) == _host(given)
    except ValueError:  # malformed port
        return None
    prefix = f"{base.path}/r/"
    if not same_host or not given.path.startswith(prefix):
        return None
    item_id = unquote(given.path[len(prefix):].rstrip("/"))
    return item_id if item_id and "/" not in item_id else None
