"""Message and keyboard formatting for the Telegram bot.

Mixin for :class:`src.telegram_bot.TelegramCurator`; it relies on the
attributes that class sets up in ``__init__``.
"""

import asyncio
import html
import logging
import re
from typing import Optional

import telegram.error
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, ConversationHandler

from src.bot.constants import (
    BLOCKWORD_AWAITING_INPUT,
    LIKE_AWAITING_INPUT,
    NEWSLETTER_AWAITING_INPUT,
    STAR_AWAITING_INPUT,
    TELEGRAM_MESSAGE_LIMIT,
    THREAD_AWAITING_INPUT,
    VOTE_GRACE_SECONDS,
)
from src.capture import classify_message, forward_origin
from src.content import (
    is_blog_content, is_http_url, is_tweet_url, is_twitter_profile_url,
    link_previews, reply_to_preview, tweet_links,
)
from src.feedback_flow import (
    Vote,
    parse_vote_callback,
    reason_done_text,
    reason_prompt_buttons,
    reason_prompt_text,
    vote_buttons,
    vote_from_reactions,
    vote_label,
    voted_buttons,
)
from src.webhook_server import redirect_url

logger = logging.getLogger(__name__)


# Shorter than this, a clipped quote is dropped instead
MIN_QUOTE_CHARS = 200


class FormattingMixin:
    def _format_item_message(self, item: dict) -> str:
        """Format any item (tweet, article, forwarded post, note) for Telegram."""
        if item.get("content_type") == "tweet" and item.get("metrics"):
            return self._format_like_message(item)
        if item.get("article") or item.get("content_type") == "blog_post":
            return self._format_blog_like_message(item)
        author = self._escape_html(item.get("author_name") or item.get("author_username") or "note")
        header = f"<b>{author}</b>"
        if item.get("url"):
            header += f" | <a href=\"{self._link(item)}\">source</a>"
        domain = item.get("domain")
        if domain:
            header += f"  <i>#{self._escape_html(domain)}</i>"
        body = self._escape_html((item.get("text") or "")[:1200])
        return f"{header}\n\n{body}"

    def _format_thread_message(self, tweets: list[dict]) -> str:
        """Format a list of thread tweets into a single compiled message.

        Args:
            tweets: List of normalized tweet dicts, sorted chronologically

        Returns:
            Formatted HTML message string
        """
        n = len(tweets)
        author = tweets[0]["author_username"]
        last_tweet = tweets[-1]

        lines = [f"<b>Thread by @{author} ({n} tweets)</b>\n"]

        for i, tweet in enumerate(tweets, 1):
            text = self._render_text(tweet)
            lines.append(f"<b>[{i}/{n}]</b> {text}\n")

        lines.append(
            f"<a href=\"{last_tweet['url']}\">View on Twitter</a>"
        )

        return "\n".join(lines)

    def _format_blog_like_message(self, post: dict) -> str:
        """Format a blog post for like message (no score/reason header)."""
        article = post.get("article")
        if not article:
            # A stored row has no ``article``; its text is "title\n\nbody"
            text = (post.get("text") or "").strip()
            stored_title = (post.get("title") or "").strip()
            if not stored_title:
                body = text if len(text) > 100 else ""
            elif text == stored_title:
                body = ""
            else:
                body = text.removeprefix(f"{stored_title}\n\n").strip()
            article = {"title": stored_title, "body": body}
        title = self._escape_html(article.get("title") or (post.get("text") or "")[:100])
        url = post["url"]
        source = post.get("author_username") or "source"
        author_name = post.get("author_name") or source

        message = (
            f"<b>{self._escape_html(author_name)}</b> | "
            f"<a href=\"{self._link(post)}\">{source}</a>\n\n"
            f"<b>{title}</b>\n"
        )

        body = article.get("body", "")
        if body:
            preview = self._escape_html(body[:300])
            if len(body) > 300:
                preview += "..."
            message += f"\n{preview}"

        return message

    def _format_blog_scored_message(
        self,
        post: dict,
        position: Optional[tuple[int, int]] = None,
    ) -> str:
        """Format a blog post with score for newsletter digest."""
        article = post.get("article") or {}
        title = self._escape_html(article.get("title") or post.get("title") or (post.get("text") or "")[:100])
        source = post.get("author_username") or "source"
        author_name = post.get("author_name") or source

        prefix = f"<b>[{position[0]}/{position[1]}]</b>\n" if position else ""
        if post.get("exploration"):
            prefix += "🎲 <i>Exploration: scored below threshold. Vote to tell me if I missed it.</i>\n"
        feed_title = (post.get("raw_data") or {}).get("feed_title")
        via = f" · via {self._escape_html(feed_title)}" if feed_title else ""
        message = (
            f"{prefix}"
            f"<b>{self._escape_html(author_name)}</b> | "
            f"<a href=\"{self._link(post)}\">{source}</a>{via}\n\n"
            f"<b>{title}</b>\n"
        )

        body = article.get("body", "")
        if body:
            preview = self._escape_html(body[:300])
            if len(body) > 300:
                preview += "..."
            message += f"\n{preview}"

        return message

    def _format_like_message(self, tweet: dict) -> str:
        """Format tweet for like message (no score/reason header)."""
        head = (
            f"<b>@{tweet['author_username']}</b> | "
            f"<a href=\"{self._link(tweet)}\">View Tweet</a>\n\n"
            f"{self._retweet_header(tweet)}{self._quote_header(tweet)}"
        )
        return self._assemble(tweet, head, self._metrics_tail(tweet))

    @staticmethod
    def _make_blockword_buttons(keywords: list[str]) -> InlineKeyboardMarkup:
        """Build one-button-per-keyword inline keyboard keyed by index."""
        buttons = [
            [InlineKeyboardButton(f"✖ {kw}", callback_data=f"bkrm:{i}")]
            for i, kw in enumerate(keywords)
        ]
        return InlineKeyboardMarkup(buttons)

    @staticmethod
    def _format_stats_message(stats: list[dict], page: int = 1, per_page: int = 15) -> str:
        """Format author stats into a paginated table.

        Args:
            stats: List of author stat dicts from get_author_stats()
            page: Page number (1-indexed)
            per_page: Authors per page

        Returns:
            Formatted HTML message string
        """
        total_authors = len(stats)
        total_pages = max(1, (total_authors + per_page - 1) // per_page)
        page = min(page, total_pages)

        start = (page - 1) * per_page
        end = start + per_page
        page_stats = stats[start:end]

        total_votes = sum(s["total_votes"] for s in stats)

        lines = [f"Author Performance (Page {page}/{total_pages})\n"]
        lines.append(f" #  {'Author':<16} Score  Up Dn  Avg")
        lines.append("-" * 42)

        for i, s in enumerate(page_stats, start=start + 1):
            username = s["author_username"]
            prefix = ""
            if s["is_favorite"]:
                prefix = "\u2b50"
            elif s["is_muted"]:
                prefix = "\U0001f507"

            display = prefix + username
            if len(display) > 15:
                display = display[:14] + "\u2026"

            score = f"{s['weighted_score']:.2f}"
            avg = f"{s['avg_filter_score']:.0f}" if s["avg_filter_score"] else " -"

            lines.append(
                f"{i:>2}  {display:<16} {score}  {s['up']:>2} {s['down']:>2}  {avg:>3}"
            )

        lines.append("")
        lines.append("Score = weighted signal ratio (tweets 1.0x, RTs 0.5x)")
        lines.append(f"Total authors: {total_authors} | Total votes: {total_votes}")
        if total_pages > 1:
            lines.append(f"/stats {page + 1 if page < total_pages else 1} \u2192 {'next' if page < total_pages else 'first'} page")

        return "<pre>" + "\n".join(lines) + "</pre>"

    @staticmethod
    def _make_tweet_buttons(
        item_id: str,
        username: Optional[str],
        fav_label: str = "⭐ Author",
        mute_label: str = "🔇 Mute",
        quoted_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        quoted_label: Optional[str] = None,
        parent_label: Optional[str] = None,
    ) -> InlineKeyboardMarkup:
        """Vote row (🔥 👍 👎 😐) plus author controls when a username is known,
        plus "vote the quoted tweet" / "vote the parent tweet" rows when
        ``quoted_id`` / ``parent_id`` are given."""
        return vote_buttons(
            item_id, username, fav_label=fav_label, mute_label=mute_label,
            quoted_id=quoted_id, parent_id=parent_id,
            quoted_label=quoted_label, parent_label=parent_label,
        )

    def _link(self, item: dict) -> str:
        """Tracking link for an item when configured, else its real URL."""
        return redirect_url(self.redirect_base_url, item["item_id"]) or item["url"]

    def _format_tweet_message(
        self,
        tweet: dict,
        position: Optional[tuple[int, int]] = None,
        hide_parent: bool = False,
    ) -> str:
        """Format tweet for Telegram message.

        Args:
            tweet: Tweet dictionary
            position: Optional (index, total) for digest numbering, 1-indexed.
            hide_parent: Skip the replied-to preview (the parent is its own
                message right above this one in the digest).

        Returns:
            Formatted message string (HTML)
        """
        prefix = f"<b>[{position[0]}/{position[1]}]</b>\n" if position else ""
        if tweet.get("exploration"):
            prefix += "🎲 <i>Exploration: scored below threshold. Vote to tell me if I missed it.</i>\n"
        head = (
            f"{prefix}"
            f"<b>@{tweet['author_username']}</b> | "
            f"<a href=\"{self._link(tweet)}\">View Tweet</a>\n\n"
            f"{self._retweet_header(tweet)}{self._quote_header(tweet)}"
        )
        return self._assemble(tweet, head, self._metrics_tail(tweet), hide_parent)

    def _metrics_tail(self, tweet: dict) -> str:
        metrics = tweet.get("metrics", {})
        return (
            f"\n\n❤️ {self._format_number(metrics.get('likes', 0))}  "
            f"🔁 {self._format_number(metrics.get('retweets', 0))}  "
            f"💬 {self._format_number(metrics.get('replies', 0))}"
        )

    def _assemble(self, tweet: dict, head: str, tail: str, hide_parent: bool = False) -> str:
        """``head`` + parent preview + text/article + quoted block + link
        cards + ``tail``, kept within Telegram's message limit.

        When the full rendering would not fit, the parent preview shrinks
        to its header line, then the quoted block is shortened to what is
        left (dropped if that is too little to read), then the tweet's own
        text is clipped; link cards only use what is left.
        """
        budget = TELEGRAM_MESSAGE_LIMIT - len(head) - len(tail)
        body = self._article_block(tweet) or self._render_text(tweet)
        quoted = self._quoted_block(tweet)
        reply_full = self._reply_block(tweet, hide_parent)
        reply_head = self._reply_block(tweet, hide_parent, quote=False)
        for parts in (
            (reply_full, body, quoted),
            (reply_head, body, quoted),
            (reply_head, body, self._quoted_block(tweet, budget - len(reply_head) - len(body))),
        ):
            if sum(len(p) for p in parts) <= budget:
                break
        else:
            parts = (reply_head, self._render_text_clipped(tweet, budget - len(reply_head)), "")
        message = head + "".join(parts)
        message += self._link_cards(tweet, budget=budget - (len(message) - len(head)))
        return message + tail

    def _article_block(self, tweet: dict) -> str:
        """"[Article] title" plus a 300-char body preview for X Articles, else empty."""
        article = tweet.get("article")
        if not article:
            return ""
        title = self._escape_html(article["title"])
        article_url = article.get("url")
        if article_url:
            block = f"<b>[Article]</b> <a href=\"{article_url}\">{title}</a>\n"
        else:
            block = f"<b>[Article]</b> {title}\n"
        body = article.get("body", "")
        if body:
            preview = self._escape_html(body[:300])
            if len(body) > 300:
                preview += "..."
            block += f"{preview}\n"
        return block

    def _quoted_block(self, tweet: dict, limit: Optional[int] = None) -> str:
        """The quoted tweet as a ``┃``-prefixed block under the text, else
        empty. With ``limit``, its text is clipped (with "…") so the block
        fits; empty if fewer than ``MIN_QUOTE_CHARS`` of it would remain."""
        quoted = tweet.get("quoted_tweet")
        if not quoted:
            return ""
        qt_author = self._escape_html(quoted["author_username"])
        raw = quoted.get("text") or ""

        def render(text: str) -> str:
            lines = self._escape_html(text).split("\n")
            body = "\n".join(f"┃ {line}" for line in lines)
            return f"\n\n┃ <b>@{qt_author}:</b>\n{body}"

        block = render(raw)
        if limit is None or len(block) <= limit:
            return block
        # The longest prefix that fits, by bisection: escaping is uneven, so
        # the rendered length can't be predicted from the raw one. It must
        # keep at least MIN_QUOTE_CHARS of text (counted after the clip's
        # rstrip), or the quote is left out.
        def fits(n: int) -> Optional[str]:
            clipped = self._clip(raw, n)
            if len(clipped.removesuffix("…")) < MIN_QUOTE_CHARS:
                return None
            block = render(clipped)
            return block if len(block) <= limit else None

        best = fits(MIN_QUOTE_CHARS)
        if best is None:
            return ""
        lo, hi = MIN_QUOTE_CHARS, len(raw) - 1  # the whole text did not fit
        while lo < hi:
            mid = (lo + hi + 1) // 2
            block = fits(mid)
            if block is None:
                hi = mid - 1
            else:
                lo, best = mid, block
        return best

    def _render_text_clipped(self, tweet: dict, limit: int) -> str:
        """``_render_text`` of the tweet with its raw text clipped so the
        rendered (escaped, linkified) result fits in ``limit`` characters.
        Clipping happens on the raw text so no HTML tag is cut in half."""
        raw = tweet.get("text") or ""
        n = len(raw)
        rendered = self._render_text(tweet)
        for _ in range(8):
            if len(rendered) <= limit:
                return rendered
            # Escaping only grows text, so shrink the raw length in
            # proportion to the overflow (minus one for the ellipsis).
            n = max(0, int(n * limit / len(rendered)) - 1)
            rendered = self._render_text(dict(tweet, text=self._clip(raw, n)))
        return rendered if len(rendered) <= limit else ""

    def _render_text(self, tweet: dict) -> str:
        """Escaped tweet text with t.co links replaced by readable anchors.

        External links become ``<a href=expanded>display</a>``; photo/video
        links to the tweet itself are dropped (they only point back at the
        post); other x.com links keep their display form as anchors.
        """
        text = self._escape_html(tweet.get("text") or "")
        for link in tweet_links(tweet):
            if link["media"]:
                replacement = ""
            else:
                replacement = (
                    f'<a href="{self._escape_url(link["url"])}">'
                    f'{self._escape_html(link["display"])}</a>'
                )
            text = text.replace(link["tco"], replacement)
        return text.strip()

    @staticmethod
    def _escape_url(url: str) -> str:
        """Escape a URL for an href attribute: quotes too, and no unescaping
        first (``_escape_html`` would turn ``&copy=`` into ``©=``)."""
        return html.escape(url or "", quote=True)

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[:limit].rstrip() + "…"

    def _link_cards(self, tweet: dict, budget: Optional[int] = None) -> str:
        """Title/description cards for external links, from X's unwound metadata.

        ``budget`` is the number of characters the cards may add to the
        message; cards that don't fit are dropped (description first,
        then the whole card) so a deliverable tweet never becomes too long.
        """
        out = ""
        for link in link_previews(tweet):
            head = (
                f'\n\n🔗 <a href="{self._escape_url(link["url"])}">'
                f'<b>{self._escape_html(self._clip(link["title"], 120))}</b></a>'
            )
            desc = link.get("description")
            body = f"\n<i>{self._escape_html(self._clip(desc, 200))}</i>" if desc else ""
            for card in (head + body, head):
                if budget is None or len(out) + len(card) <= budget:
                    out += card
                    break
            else:
                break
        return out

    def _retweet_header(self, tweet: dict) -> str:
        """Render a "🔁 retweeted by @retweeter" header for retweets, else empty.

        Falls back to raw_data for DB-retrieved tweets where the top-level
        field isn't reconstructed.
        """
        if not tweet.get("is_retweet"):
            return ""
        raw = tweet.get("raw_data") or {}
        retweeted_by = tweet.get("retweeted_by") or raw.get("retweeted_by")
        if retweeted_by:
            retweeter = self._escape_html(retweeted_by.get("author_username", ""))
            return f"🔁 retweeted by <b>@{retweeter}</b>\n\n"
        # Rows written before retweets were stored as the original
        retweeted_from = tweet.get("retweeted_from") or raw.get("retweeted_from")
        if not retweeted_from:
            return "🔁 <i>retweet</i>\n\n"
        original_author = self._escape_html(retweeted_from.get("author_username", ""))
        return f"🔁 via <b>@{original_author}</b>\n\n"

    def _reply_block(self, tweet: dict, hide_parent: bool = False, quote: bool = True) -> str:
        """"↩️ replying to @parent" plus a clipped quote of the parent tweet,
        placed above the reply's own text. Only the header when the parent's
        text is unknown, it is shown as its own message (``hide_parent``),
        or the quote is not wanted (``quote=False``)."""
        reply_to = reply_to_preview(tweet)
        if not reply_to:
            return ""
        parent_author = reply_to.get("author_username") or ""
        if hide_parent and parent_author.lower() == (tweet.get("author_username") or "").lower():
            return ""  # own thread, already under a "Thread by" header
        header = f"↩️ replying to <b>@{self._escape_html(parent_author)}</b>\n"
        text = (reply_to.get("text") or "").strip()
        if hide_parent or not quote or not text:
            return header + "\n"
        lines = self._escape_html(self._clip(text, 300)).split("\n")
        block = "\n".join(f"┃ {line}" for line in lines)
        return f"{header}{block}\n\n"

    def _quote_header(self, tweet: dict) -> str:
        """Render a "💬 quoting @quoted_author" header for quote tweets, else empty."""
        quoted = tweet.get("quoted_tweet")
        if not quoted:
            return ""
        quoted_author = self._escape_html(quoted.get("author_username", ""))
        return f"💬 quoting <b>@{quoted_author}</b>\n\n"

    @staticmethod
    def _escape_html(text: str) -> str:
        """Escape HTML special characters.

        Args:
            text: Raw text

        Returns:
            HTML-escaped text
        """
        text = html.unescape(text)
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    @staticmethod
    def _format_number(num: int) -> str:
        """Format large numbers with K/M suffix.

        Args:
            num: Number to format

        Returns:
            Formatted string
        """
        if num >= 1_000_000:
            return f"{num / 1_000_000:.1f}M"
        elif num >= 1_000:
            return f"{num / 1_000:.1f}K"
        return str(num)
