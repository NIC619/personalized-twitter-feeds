"""Newsletter extraction and RSS feed subscriptions.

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
    THREAD_AWAITING_INPUT,
    VOTE_GRACE_SECONDS,
)
from src.capture import classify_message, forward_origin
from src.content import is_blog_content, is_http_url, is_tweet_url, is_twitter_profile_url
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

# Longest href the below-threshold list links; longer ones show the title
# unlinked so one URL cannot push a message past Telegram's size limits.
MAX_LIST_HREF = 1000
LIST_BUTTONS_PER_ROW = 5
MAX_LIST_BUTTONS = 100  # Telegram's limit for one message's keyboard


class FeedsMixin:
    async def _handle_newsletter(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Handle /newsletter: extract the links in an issue, score, send the good ones."""
        if not self.newsletter_callback:
            await update.message.reply_text("Newsletter feature not available.")
            return ConversationHandler.END
        if not context.args:
            await update.message.reply_text(
                "Send me the newsletter issue URL.\n\n/cancel to abort."
            )
            return NEWSLETTER_AWAITING_INPUT
        await self._process_newsletter(update, context.args[0])
        return ConversationHandler.END

    async def _handle_newsletter_input(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        arg = update.message.text.strip().split()[0] if update.message.text.strip() else ""
        if not arg:
            await update.message.reply_text("No input received. Try again or /cancel.")
            return NEWSLETTER_AWAITING_INPUT
        await self._process_newsletter(update, arg)
        return ConversationHandler.END

    async def _handle_newsletter_cancel(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        await update.message.reply_text("Cancelled.")
        return ConversationHandler.END

    async def _process_newsletter(self, update: Update, url: str) -> None:
        if not is_http_url(url):
            await update.message.reply_text(f"Not a URL: {url}")
            return
        await update.message.reply_text("Reading the issue and scoring its links…")
        try:
            result = await self.newsletter_callback(url)
        except Exception as e:
            logger.error(f"Error processing newsletter {url}: {e}", exc_info=True)
            await update.message.reply_text(f"Error processing newsletter: {e}")
            return
        if not result or not (result.get("entries") or result.get("essay_id")):
            await update.message.reply_text("No linked items found in that page.")
            return
        await self._send_newsletter_result(update.message.reply_text, result)

    async def _send_newsletter_result(
        self, reply, result: dict,
        retry_hint: str = "send /newsletter again to retry them",
    ) -> bool:
        """Summary line, then the items that passed and the below-threshold
        list, for ``/newsletter`` and the "score its links" button. Returns
        whether everything was scored and sent."""
        items = result.get("items") or []
        below = result.get("below") or []
        unscored = result.get("unscored") or 0
        markup = None
        if result.get("essay_id"):
            reply_text = (
                "Read as an essay: scored as one article"
                + (" and it passed." if items else ", below the threshold.")
            )
            markup = self._essay_links_keyboard(result["essay_id"], result.get("entries") or 0)
        else:
            reply_text = f"Found {result['entries']} links; {len(items)} worth your time."
            if not items and below:
                reply_text += " Nothing passed the threshold."
        if unscored:
            reply_text += f" {unscored} couldn't be scored; {retry_hint}."
        ok = not unscored
        try:
            await reply(reply_text, reply_markup=markup)
        except Exception as e:
            logger.error(f"Error sending newsletter summary: {e}")
            ok = False
        sent = await self._send_scored_items(items)
        listed = await self.send_below_threshold(below, result.get("threshold"))
        return ok and len(sent) == len(items) and listed

    @staticmethod
    def _essay_links_keyboard(essay_id: str, links: int) -> Optional[InlineKeyboardMarkup]:
        """"Score its links instead" for an issue read as an essay."""
        if not links:
            return None
        label = f"🔗 Not an essay? Score its {links} link{'s' if links != 1 else ''}"
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"nl_links:{essay_id}"),
        ]])

    async def _handle_essay_links(self, query, essay_id: str) -> None:
        """The "score its links" button of an essay: extract nothing new,
        score the links kept on the essay item and send them like a digest.
        The button goes away while it runs, and comes back unless every link
        was scored and sent, so tapping it again retries."""
        if not self.essay_links_callback or essay_id in self._essay_links_running:
            return
        self._essay_links_running.add(essay_id)
        keyboard = getattr(query.message, "reply_markup", None)
        done = False
        try:
            await self._set_keyboard(query.message.message_id, None, query=query)
            try:
                result = await self.essay_links_callback(essay_id)
            except Exception as e:
                logger.error(f"Scoring the links of {essay_id} failed: {e}", exc_info=True)
                await self._reply_quietly(query, f"Couldn't score its links: {e}")
                return
            if result is None:
                done = True
                await self._reply_quietly(query, "That essay is no longer stored.")
                return
            if not (result.get("items") or result.get("below") or result.get("unscored")):
                done = True
                await self._reply_quietly(query, "No links left to send from that issue.")
                return
            done = await self._send_newsletter_result(
                query.message.reply_text, result, retry_hint="tap the button again to retry them",
            )
        finally:
            self._essay_links_running.discard(essay_id)
            if not done:
                await self._set_keyboard(query.message.message_id, keyboard, query=query)

    @staticmethod
    async def _reply_quietly(query, text: str) -> None:
        try:
            await query.message.reply_text(text)
        except Exception as e:
            logger.error(f"Error replying: {e}")

    async def _send_item(
        self, item: dict, position: Optional[tuple[int, int]] = None,
        hide_parent: bool = False, link_labels: Optional[dict] = None,
    ) -> Optional[int]:
        """Send any scored item with the vote keyboard (articles use the article layout).

        Items without a ``content_type`` are tweets (rows written before the
        column existed, and the X client's dicts before they carried it).
        """
        if (item.get("content_type") or "tweet") == "tweet":
            return await self.send_tweet(
                item, position=position, hide_parent=hide_parent, link_labels=link_labels,
            )
        message = self._format_blog_scored_message(item, position=position)
        try:
            sent = await self.application.bot.send_message(
                chat_id=self.chat_id,
                text=message,
                reply_markup=self._make_tweet_buttons(item["item_id"], item.get("author_username")),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error(f"Error sending item {item['item_id']}: {e}")
            return None
        self._message_items[sent.message_id] = item["item_id"]
        return sent.message_id

    async def _send_scored_items(
        self, items: list[dict], on_sent=None,
    ) -> list[tuple[dict, int]]:
        """Send on-demand scored items (newsletter, inbox); persist message ids
        item by item, through ``on_sent(item, message_id)`` when given."""
        sent: list[tuple[dict, int]] = []
        for i, item in enumerate(items, 1):
            self._tweet_authors[item["item_id"]] = item.get("author_username")
            msg_id = await self._send_item(item, position=(i, len(items)))
            if msg_id:
                sent.append((item, msg_id))
                if on_sent:
                    self._message_items[msg_id] = item["item_id"]
                    try:
                        await on_sent(item, msg_id)
                    except Exception as e:
                        logger.warning(f"Recording delivery of {item['item_id']} failed: {e}")
                else:
                    await self._remember_sent(item["item_id"], msg_id)
            if msg_id and i < len(items):
                await asyncio.sleep(0.5)
        return sent

    async def send_issue_digest(
        self, title: str, items: list[dict], total: int, on_sent=None,
        passing: Optional[int] = None, essay: Optional[dict] = None,
        header: bool = True,
    ) -> list[tuple[dict, int]]:
        """One newsletter issue: a header line (unless ``header`` is False),
        then its items above threshold. Arguments as ``send_issue_header``."""
        if not self.application:
            return []
        if header:
            await self.send_issue_header(title, total, passing=len(items) if passing is None else passing, essay=essay)
        return await self._send_scored_items(items, on_sent=on_sent)

    async def send_issue_header(
        self, title: str, total: int, passing: int, essay: Optional[dict] = None,
    ) -> bool:
        """An issue's header line; returns whether it was sent.

        ``passing`` is how many of the issue's links passed (a retry may send
        fewer). ``essay`` is the issue's own item when it was read as an
        essay: the header says so and offers scoring its ``total`` links."""
        if not self.application:
            return False
        markup = None
        if essay:
            verdict = "it passed" if passing else "below the threshold"
            header = (
                f"📧 <b>{self._escape_html(title)}</b>\n"
                f"Read as an essay: scored as one article, {verdict}."
            )
            markup = self._essay_links_keyboard(essay["item_id"], total)
        else:
            header = f"📧 <b>{self._escape_html(title)}</b>\n{passing} of {total} links worth your time."
        try:
            await self.application.bot.send_message(
                chat_id=self.chat_id, text=header, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=markup,
            )
        except Exception as e:
            logger.error(f"Error sending issue header: {e}")
            return False
        return True

    def _format_below_threshold(
        self, items: list[dict], threshold: int, earlier: int = 0,
    ) -> list[tuple[str, Optional[InlineKeyboardMarkup]]]:
        """The issue's links that did not pass, best first, as one or more
        (text, keyboard) messages, each under Telegram's 4096-character
        limit. Links are numbered across messages; each message's buttons
        open its own numbers as votable items. ``earlier`` counts
        below-threshold links scored before (not repeated here)."""
        ranked = sorted(items, key=lambda i: i.get("filter_score") or 0, reverse=True)
        if ranked:
            head = f"🔽 <b>Below threshold ({threshold})</b> · {len(ranked)} not sent"
            if earlier:
                head += f"\n<i>+{earlier} scored earlier, not repeated</i>"
            head += "\n<i>Tap a number to open that item and vote on it.</i>"
        else:
            head = f"🔽 <i>{earlier} below threshold ({threshold}), scored earlier, not repeated</i>"
        messages, current = [], head
        buttons: list[InlineKeyboardButton] = []

        def _flush() -> None:
            rows = [
                buttons[i : i + LIST_BUTTONS_PER_ROW]
                for i in range(0, len(buttons), LIST_BUTTONS_PER_ROW)
            ]
            messages.append((current, InlineKeyboardMarkup(rows) if rows else None))

        for number, item in enumerate(ranked, 1):
            title = self._escape_html(self._clip(
                (item.get("article") or {}).get("title") or item.get("title") or item["url"], 120,
            ))
            href = self._escape_url(self._link(item))
            # A huge URL would blow the message budget: show the title unlinked
            linked = f'<a href="{href}">{title}</a>' if len(href) <= MAX_LIST_HREF else title
            line = f"\n\n{number}. <b>{item.get('filter_score')}</b> · {linked}"
            source = item.get("author_name") or item.get("author_username")
            if source:
                line += f" — {self._escape_html(self._clip(source, 40))}"
            if item.get("filter_reason"):
                line += f"\n<i>{self._escape_html(self._clip(item['filter_reason'], 200))}</i>"
            if len(current) + len(line) > 3800 or len(buttons) >= MAX_LIST_BUTTONS:
                _flush()
                current, buttons = line.lstrip("\n"), []
            else:
                current += line
            buttons.append(InlineKeyboardButton(
                str(number), callback_data=f"item:{item['item_id']}",
            ))
        _flush()
        return messages

    async def send_below_threshold(
        self, items: list[dict], threshold: int, earlier: int = 0,
    ) -> bool:
        """List a newsletter issue's links that scored below the threshold, so
        nothing it linked disappears silently. A failed send is logged;
        returns whether every part was sent."""
        if not (items or earlier):
            return True
        if not self.application:
            return not items  # links to list but no way to send them
        ok = True
        for text, keyboard in self._format_below_threshold(items, threshold, earlier):
            try:
                await self.application.bot.send_message(
                    chat_id=self.chat_id, text=text, parse_mode="HTML",
                    disable_web_page_preview=True, reply_markup=keyboard,
                )
            except Exception as e:
                logger.error(f"Error sending below-threshold list: {e}")
                ok = False
        return ok

    async def _handle_inbox(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/inbox: process newsletter emails now instead of waiting for the daily run."""
        if not self.inbox_callback:
            await update.message.reply_text(
                "Email ingestion is not configured (set EMAIL_IMAP_HOST / USER / PASSWORD)."
            )
            return
        await update.message.reply_text("Checking the mailbox…")
        try:
            summary = await self.inbox_callback()
        except Exception as e:
            logger.error(f"Inbox check failed: {e}", exc_info=True)
            await update.message.reply_text(f"Inbox check failed: {e}")
            return
        if summary.get("busy"):
            await update.message.reply_text("Already processing the inbox; results will arrive shortly.")
            return
        if not summary.get("emails"):
            await update.message.reply_text("No new newsletter emails.")
            return
        await update.message.reply_text(
            f"Processed {summary['emails']} issue(s): {summary['entries']} links, "
            f"{summary['sent']} sent."
        )

    async def _handle_feed(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/feed add URL | list | remove N-or-URL."""
        args = context.args or []
        sub = args[0].lower() if args else "list"
        if sub == "add" and len(args) >= 2:
            if not self.feed_add_callback:
                await update.message.reply_text("Feeds not available.")
                return
            for url in args[1:]:
                await update.message.reply_text(f"Looking for a feed at {url}…")
                try:
                    feed = await self.feed_add_callback(url)
                except Exception as e:
                    logger.error(f"Error adding feed {url}: {e}")
                    await update.message.reply_text(f"Error adding feed: {e}")
                    continue
                if not feed:
                    await update.message.reply_text(
                        f"No RSS/Atom feed found for {url}. Send me the feed URL directly if you know it."
                    )
                    continue
                await update.message.reply_text(
                    f"📡 Subscribed: <b>{self._escape_html(feed.get('title') or feed['url'])}</b>\n"
                    f"{self._escape_html(feed['url'])}\n"
                    f"{feed.get('entries', 0)} entries seen; new ones arrive with the daily digest.",
                    parse_mode="HTML", disable_web_page_preview=True,
                )
            return
        if sub == "remove" and len(args) >= 2:
            if not self.feed_remove_callback:
                await update.message.reply_text("Feeds not available.")
                return
            target = args[1]
            if target.isdigit():
                shown = self._feed_list.get(str(update.message.chat_id)) or []
                idx = int(target) - 1
                if idx < 0 or idx >= len(shown):
                    await update.message.reply_text("Run /feed list first, then /feed remove N.")
                    return
                target = shown[idx]["url"]
            try:
                await self.feed_remove_callback(target)
            except Exception as e:
                await update.message.reply_text(f"Error removing feed: {e}")
                return
            await update.message.reply_text(f"Removed {target}")
            return
        if sub in ("list", "ls") or not args:
            if not self.feed_list_callback:
                await update.message.reply_text("Feeds not available.")
                return
            feeds = await self.feed_list_callback()
            self._feed_list[str(update.message.chat_id)] = feeds
            if not feeds:
                await update.message.reply_text("No feeds yet. /feed add <site or feed URL>")
                return
            lines = [f"📡 <b>Feeds</b> ({len(feeds)})"]
            for i, f in enumerate(feeds, 1):
                err = f" ⚠️ {f['error_count']} errors" if f.get("error_count") else ""
                lines.append(f"{i}. {self._escape_html(f.get('title') or f['url'])}{err}\n   {self._escape_html(f['url'])}")
            lines.append("\n/feed add URL · /feed remove N")
            await update.message.reply_text("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)
            return
        await update.message.reply_text("Usage: /feed add URL | /feed list | /feed remove N")
