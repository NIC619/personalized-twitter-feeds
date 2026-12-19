"""Vote flow: buttons, reactions, undo, model-proposed reasons, click-tracking resolver.

Mixin for :class:`src.telegram_bot.TelegramCurator`; it relies on the
attributes that class sets up in ``__init__``.
"""

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import NamedTuple, Optional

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
from src.content import (
    is_blog_content, is_http_url, is_tweet_url, is_twitter_profile_url, parent_item_id,
)
from src.feedback_flow import (
    ALREADY_HERE,
    PROMPT_LOST,
    PROMPT_OUTDATED,
    VOTE_CHANGED,
    VOTE_GONE,
    VOTE_UNSAVED,
    Vote,
    link_label_key,
    parse_reason_callback,
    parse_reason_prompt,
    parse_vote_callback,
    quoted_item_id,
    reason_done_text,
    reason_edit_text,
    reason_prompt_buttons,
    reason_prompt_text,
    reason_skipped_text,
    vote_buttons,
    vote_from_reaction_set,
    vote_from_reactions,
    vote_label,
    voted_buttons,
)
from src.webhook_server import redirect_url

logger = logging.getLogger(__name__)

_CLOSED_PROMPTS_KEPT = 1000


@dataclass
class PromptMeta:
    """Which vote a reason prompt belongs to."""
    vote: Vote
    voted_message_id: Optional[int]  # the item message that was voted on
    adopted: bool  # recovered from the message text after a restart
    generation: Optional[int] = None  # live prompts: the vote generation it was proposed for
    signal_id: Optional[int] = None  # recovered prompts: the exact vote row, from the DB link


class Recovery(NamedTuple):
    """Outcome of re-adopting a prompt this process does not track.

    status: "adopted" (``prompt`` set), "expired" (tell the user ``text``),
    "retry" (the link lookup failed; nothing changed, try again later),
    "unprovable" (can't tie it to a vote: ✏️ re-arms a legacy prompt),
    "ignore" (not an open prompt at all: leave it alone).
    """
    status: str
    prompt: Optional[tuple[int, str]] = None
    text: Optional[str] = None
    item_id: Optional[str] = None


LOOKUP_FAILED = "⚠️ Couldn't check that message right now. Reply again in a moment."
UNKNOWN_VOTE = (
    "⌛ I can't tell which vote that was for, so nothing was saved. To set the reason, "
    "send the item's link followed by your reason (start with :dislike for a 👎)."
)
_LINK_ATTEMPTS = 3
_RETRY_TEXT = "⚠️ Couldn't check that prompt right now. Try again in a moment."


def _had_message(item: dict) -> bool:
    """The item was put in a chat before, by a digest or (with no delivery
    time) opened by hand. A new card then keeps that delivery time, or lack
    of one."""
    return bool(item.get("sent_to_telegram") or item.get("telegram_message_id"))


def _row_vote(row: Optional[dict]) -> Optional[tuple[Vote, tuple]]:
    """(vote, (source, message_id)) of a saved vote row, or None."""
    if not row:
        return None
    return (
        Vote(row["value"], row.get("strength") or 1),
        (row.get("source"), row.get("telegram_message_id")),
    )


def _reply_target_missing(error: Exception) -> bool:
    """True if Telegram refused a reply because the message replied to is
    gone ("Message to be replied not found" and its variants), as opposed to
    chat-level errors such as "Chat not found"."""
    text = str(error).lower()
    return (
        isinstance(error, telegram.error.BadRequest)
        and "repl" in text and "not found" in text
    )


class FeedbackMixin:
    async def _handle_feedback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle feedback button press."""
        query = update.callback_query
        try:
            await query.answer()
        except (telegram.error.BadRequest, telegram.error.NetworkError):
            logger.warning(f"Callback query answer failed, processing anyway: {query.data}")

        data = query.data

        try:
            await self._dispatch_feedback(query, data)
        except (telegram.error.BadRequest, telegram.error.NetworkError) as e:
            logger.debug(f"Error handling callback {data}: {e}")

    async def _dispatch_feedback(
        self, query, data: str
    ) -> None:
        """Dispatch feedback callback by type. Caller catches BadRequest."""
        # Handle blocked-keyword removal: "bkrm:{index}"
        if data.startswith("bkrm:"):
            await self._handle_blockword_remove(query, data)
            return

        # Handle vote: "vote:{item_id}:{up|down}[:{strength}]"
        if data.startswith("vote:"):
            parsed = parse_vote_callback(data)
            if not parsed:
                return
            item_id, vote = parsed
            await self._record_vote(
                item_id, vote, query.message.message_id, source="button",
                grace=True, query=query,
            )

        # Reason prompt: "rsn_ok|rsn_edit|rsn_skip:{item_id}"
        elif data.startswith(("rsn_ok:", "rsn_edit:", "rsn_skip:")):
            parsed = parse_reason_callback(data)
            if not parsed:
                return
            action, item_id, voted_message_id = parsed
            msg_id = getattr(query.message, "message_id", None)
            prompt = self._item_prompts.get(item_id)
            if prompt is None or prompt[0] != msg_id:
                rec = await self._recover_prompt(
                    item_id, query.message, voted_message_id,
                    allow_revoted=action == "rsn_skip",
                    reply_parent=True,
                )
                if rec.status == "expired":
                    await self._expire_reason_prompt(query, rec.text)
                elif rec.status == "retry":
                    try:
                        await query.message.reply_text(_RETRY_TEXT)
                    except Exception:
                        pass
                if rec.status != "adopted":
                    return
                prompt = rec.prompt
            if action == "rsn_ok":
                if await self._confirm_reason(item_id, prompt[1]) == "error":
                    try:
                        await query.message.reply_text("⚠️ Couldn't save the reason. Tap ✅ to try again.")
                    except Exception:
                        pass
            elif action == "rsn_edit":
                # Keep the prompt text and keyboard: the reply can then be
                # matched to its vote even after a restart, and ✅ / Skip
                # still work if the user changes their mind.
                meta = self._prompt_meta.get(item_id)
                vote = meta.vote if meta else self._item_votes.get(item_id) or Vote("up", 1)
                try:
                    await query.edit_message_text(
                        reason_edit_text(vote, self._escape_html(prompt[1])),
                        parse_mode="HTML",
                        # The voted-message id marks a prompt of the linking
                        # era (recovery then requires its DB link); a legacy
                        # prompt adopted without a link keeps the old keyboard.
                        reply_markup=reason_prompt_buttons(
                            item_id,
                            None if meta is None or (meta.adopted and meta.signal_id is None)
                            else meta.voted_message_id,
                        ),
                    )
                except Exception:
                    pass
            else:  # skip
                self._item_prompts.pop(item_id, None)
                self._reason_prompts.pop(msg_id, None)
                self._mark_prompt_closed(msg_id)
                meta = self._prompt_meta.pop(item_id, None)
                vote = meta.vote if meta else self._item_votes.get(item_id)
                try:
                    await query.edit_message_text(
                        reason_skipped_text(vote), parse_mode="HTML",
                    )
                except Exception:
                    pass

        # "Rest are meh": "meh:{since_ts}:{until_ts}" → skip the unvoted items of that run
        elif data.startswith("meh:"):
            await self._handle_meh(query, data)

        # Quoted / parent tweet: "qt:{item_id}" → point at its message if it
        # was already sent, else post it with its own vote keyboard
        elif data.startswith("qt:"):
            _, _, quoted_id = data.partition(":")
            await self._bring_up_item(quoted_id, query.message.message_id)

        # Numbered button of a below-threshold list: "item:{item_id}" → the
        # same, for a stored item of any type
        elif data.startswith("item:"):
            _, _, item_id = data.partition(":")
            await self._bring_up_item(item_id, query.message.message_id, manual=True)

        # Issue read as an essay: "nl_links:{essay item_id}" → score its links
        elif data.startswith("nl_links:"):
            _, _, essay_id = data.partition(":")
            await self._handle_essay_links(query, essay_id)

        # Handle undo: "undo:{item_id}"
        elif data.startswith("undo:"):
            _, _, item_id = data.partition(":")
            pending = self._pending_feedback.get(item_id)
            if pending and pending["message_id"] != query.message.message_id:
                # The vote in progress was cast on another card: not this
                # button's to undo. Just take the stale button away.
                logger.info(f"Stale undo: item={item_id}, voted on another card since")
                links = await self._links_for(item_id, query)
                await self._set_keyboard(
                    query.message.message_id,
                    self._make_tweet_buttons(item_id, self._tweet_authors.get(item_id), **links),
                    query=query,
                )
                return
            if pending is None or pending.get("writing"):
                logger.info(f"Undo too late: item={item_id}, already saved")
                vote = self._item_votes.get(item_id)
                if vote is not None:
                    # The undo window closed: take the dead button away
                    await self._set_keyboard(
                        query.message.message_id,
                        voted_buttons(item_id, vote, undo=False), query=query,
                    )
                return
            generation = self._vote_generation.get(item_id)
            await self._cancel_vote(item_id, restore_keyboard=False)
            if self._vote_generation.get(item_id) != generation:
                return  # voted again meanwhile: that vote's keyboard stays
            self._item_votes.pop(item_id, None)
            self._vote_origins.pop(item_id, None)
            links = await self._links_for(item_id, query)  # also restores the author
            # Voting on a card again (a pasted link) leaves its earlier vote
            # saved: undoing goes back to that one. "Rest are meh" never took
            # the vote buttons away, so its skips don't either.
            saved = await self._saved_vote(item_id)
            if self._vote_generation.get(item_id) != generation:
                return
            if saved and saved[1][0] != "meh":
                self._item_votes[item_id], self._vote_origins[item_id] = saved
            await self._set_keyboard(
                query.message.message_id,
                self._current_keyboard(item_id, self._tweet_authors.get(item_id), **links),
                query=query, item_id=item_id, generation=generation,
            )
            logger.info(f"Feedback undone: item={item_id}")

        # Handle favorite author: "fav:{username}:{item_id}" (username empty
        # when it would not fit: the item's stored author)
        elif data.startswith("fav:"):
            parts = data.split(":")
            if len(parts) != 3:
                return

            _, username, item_id = parts
            username = username or await self._author_of(item_id, query)
            if not username:
                return

            state = None
            if self.favorite_author_callback:
                try:
                    state = await self.favorite_author_callback(username=username)
                    logger.info(f"Toggle favorite @{username} → {state}")
                except Exception as e:
                    logger.error(f"Error toggling favorite author: {e}")

            label = f"⭐ @{username}" if state == "favorited" else f"⭐ Author"
            links = await self._links_for(item_id, query)
            await self._set_keyboard(
                query.message.message_id,
                lambda: self._current_keyboard(item_id, username, fav_label=label, **links),
                query=query,
            )

        # Handle mute author: "mute:{username}:{item_id}"
        elif data.startswith("mute:"):
            parts = data.split(":")
            if len(parts) != 3:
                return

            _, username, item_id = parts
            username = username or await self._author_of(item_id, query)
            if not username:
                return

            state = None
            if self.mute_author_callback:
                try:
                    state = await self.mute_author_callback(username=username)
                    logger.info(f"Toggle mute @{username} → {state}")
                except Exception as e:
                    logger.error(f"Error toggling mute author: {e}")

            label = f"🔇 @{username}" if state == "muted" else f"🔇 Mute"
            links = await self._links_for(item_id, query)
            await self._set_keyboard(
                query.message.message_id,
                lambda: self._current_keyboard(item_id, username, mute_label=label, **links),
                query=query,
            )

    async def _author_of(self, item_id: str, query) -> Optional[str]:
        """The author of the item on the tapped card, from memory or (after a
        restart) its stored row. Tells the user when it can't be found."""
        username = self._tweet_authors.get(item_id)
        if not username and self.lookup_message_callback:
            # Not through _links_for: it skips the lookup once links are known
            card = self._card_of(query.message.message_id)
            try:
                item = await self.lookup_message_callback(card)
            except Exception as e:
                logger.warning(f"Message lookup failed for {card}: {e}")
                item = None
            if item and item.get("item_id") == item_id:
                self._remember_links(item)
                username = self._tweet_authors.get(item_id)
        if not username:
            await self._notify("Couldn't look up that author. Try again in a moment.")
        return username

    def _remember_links(self, tweet: dict) -> tuple[Optional[str], Optional[str]]:
        """Note (and return) the ids of the tweet ``tweet`` quotes and the
        one it replies to, and its author, so re-rendered keyboards keep
        all their rows."""
        if tweet.get("author_username") and not self._tweet_authors.get(tweet["item_id"]):
            self._tweet_authors[tweet["item_id"]] = tweet["author_username"]
        quoted_id = quoted_item_id(tweet)
        if quoted_id:
            self._quoted_items[tweet["item_id"]] = quoted_id
        parent_id = parent_item_id(tweet)
        if parent_id:
            self._parent_items[tweet["item_id"]] = parent_id
        self._links_known.add(tweet["item_id"])
        return quoted_id, parent_id

    async def _links_for(
        self, item_id: str, query=None, message_id: Optional[int] = None
    ) -> dict:
        """``{"quoted_id": ..., "parent_id": ...}`` for ``item_id``, so a
        re-rendered keyboard keeps its quoted / parent rows. Memory first;
        after a restart, the stored item behind the message. Adds the
        buttons' ``*_label`` when they name a position in the digest."""
        quoted_id = self._quoted_items.get(item_id)
        parent_id = self._parent_items.get(item_id)
        if message_id is None and query is not None:
            message_id = query.message.message_id
        # A pointer has no keyboard of its own: it stands for the original
        message_id = self._pointer_messages.get(message_id, message_id)
        if (
            item_id not in self._links_known
            and self.lookup_message_callback
            and message_id is not None
        ):
            try:
                item = await self.lookup_message_callback(message_id)
            except Exception as e:
                logger.warning(f"Message lookup failed for {message_id}: {e}")
                item = None
            if item and item.get("item_id") == item_id:
                quoted_id, parent_id = self._remember_links(item)
        if query is not None:
            self._keep_labels(query)
        return {
            "quoted_id": quoted_id, "parent_id": parent_id,
            **self._link_labels.get(message_id, {}),
        }

    def _keep_labels(self, query) -> None:
        """Remember the quoted / parent button texts of the tapped message.
        After a restart its keyboard is the only place that still has them."""
        message = query.message
        if message.message_id in self._link_labels:
            return
        labels = {
            link_label_key(button.text): button.text
            for row in getattr(message.reply_markup, "inline_keyboard", None) or []
            for button in row
            if (button.callback_data or "").startswith("qt:")
        }
        if labels:
            self._link_labels[message.message_id] = labels

    async def _bring_up_item(
        self, quoted_id: str, tapped_message_id: Optional[int] = None,
        manual: bool = False,
    ) -> bool:
        """Bring up a quoted / parent tweet (or a listed item) so it can be
        voted on in its own right: a reply pointing at its message if it was already sent, else
        (fetched and stored) the tweet itself with the normal vote keyboard.
        ``manual``: opened from a list, so not a digest delivery; only the
        message id is recorded, and "rest are meh" never counts it."""
        here = await self._point_to_known(quoted_id, tapped_message_id)
        if here is not None:
            return here
        if not self.like_tweet_callback:
            await self._notify("Tweet lookup not available.")
            return False
        try:
            tweet = await self.like_tweet_callback(quoted_id)
        except Exception as e:
            logger.error(f"Error fetching quoted tweet {quoted_id}: {e}")
            await self._notify(f"Error loading item {quoted_id}.")
            return False
        if not tweet:
            await self._notify(
                f"Tweet {quoted_id} not found." if quoted_id.isdigit()
                else "That item is no longer stored."
            )
            return False
        self._tweet_authors[quoted_id] = tweet.get("author_username")
        # Message ids are per chat: one from another chat names a stranger here.
        stored = tweet.get("telegram_message_id")
        if stored and str(tweet.get("telegram_chat_id")) == str(self.chat_id):
            pointed = await self._point_to_sent(quoted_id, [stored])
            if pointed is not None:
                return pointed
        # A digest may have sent (or queued) it during the lookup
        here = await self._point_to_known(quoted_id, tapped_message_id)
        if here is not None:
            return here
        nested_quoted, nested_parent = self._remember_links(tweet)
        try:
            sent = await self.application.bot.send_message(
                chat_id=self.chat_id,
                text=(
                    self._format_like_message(tweet)
                    if (tweet.get("content_type") or "tweet") == "tweet"
                    else self._format_item_message(tweet)
                ),
                reply_markup=self._make_tweet_buttons(
                    quoted_id, tweet.get("author_username"),
                    quoted_id=nested_quoted, parent_id=nested_parent,
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error(f"Error sending quoted tweet {quoted_id}: {e}")
            return False
        # items.telegram_message_id holds ONE message per item. Any earlier
        # one is gone (or in another chat) by now, so this becomes it.
        await self._remember_sent(
            quoted_id, sent.message_id,
            replacement=manual or _had_message(tweet),
        )
        return True

    async def _point_to_known(
        self, quoted_id: str, tapped_message_id: Optional[int],
    ) -> Optional[bool]:
        """What this process knows without a lookup: the tweet's message if it
        was sent, or that a running digest is about to send it. None if neither."""
        pointed = await self._point_to_sent(quoted_id, sorted(
            (
                mid for mid, sent_item in self._message_items.items()
                if sent_item == quoted_id and mid not in self._pointer_messages
            ),
            reverse=True,
        ))
        if pointed is not None:
            return pointed
        runs = [r for r in self._digest_runs if quoted_id in r.pending]
        if runs:
            own = next((r for r in runs if tapped_message_id in r.messages), None)
            await self._notify(
                f"That item is coming up as #{own.pending[quoted_id]} in this digest."
                if own else "That item is coming up in a digest that is still being sent."
            )
            return True
        return None

    async def _point_to_sent(self, item_id: str, candidates: list[int]) -> Optional[bool]:
        """Reply "already here" to the first of ``candidates`` (messages the
        item was sent as) that still exists, so tapping the reply's header
        jumps to it and its vote buttons.

        Returns True if it was posted, False if it failed for any reason other
        than a missing message (the original may well be there, so no copy
        should follow), None if there is no message left to point at.
        """
        for message_id in candidates:
            try:
                pointer = await self.application.bot.send_message(
                    chat_id=self.chat_id,
                    text=ALREADY_HERE,
                    reply_to_message_id=message_id,
                )
            except Exception as e:
                if _reply_target_missing(e):
                    logger.info(f"Message {message_id} of {item_id} is gone: {e}")
                    self._message_items.pop(message_id, None)
                    continue
                logger.error(f"Error pointing at {item_id} (message {message_id}): {e}")
                return False
            # A reaction or a typed reply to the pointer is about the tweet.
            self._pointer_messages[pointer.message_id] = message_id
            self._message_items[pointer.message_id] = item_id
            return True
        return None

    async def _notify(self, text: str) -> None:
        try:
            await self.application.bot.send_message(chat_id=self.chat_id, text=text)
        except Exception as e:
            logger.debug(f"Notify failed: {e}")

    async def _item_for_message(self, message_id: int) -> Optional[str]:
        """Item sent as ``message_id``, or None. Raises if the lookup failed."""
        item_id = self._message_items.get(message_id)
        if item_id or not self.lookup_message_callback:
            return item_id
        item = await self.lookup_message_callback(message_id)
        if item:
            self._message_items[message_id] = item["item_id"]
            self._tweet_authors.setdefault(item["item_id"], item.get("author_username"))
            return item["item_id"]
        return None

    async def _send_liked_item(
        self,
        item_id: str,
        message: str,
        vote: Optional[Vote] = None,
        reason: Optional[str] = None,
        stored: Optional[dict] = None,
    ) -> bool:
        """Send a captured item and record an immediate vote (with undo).

        ``stored``: the item's row. If it already has a message in this chat,
        the vote goes on that message (with a reply pointing at it) instead
        of a copy: an item keeps one message id, so a copy would cut the
        original off from reactions and notes after a restart."""
        vote = vote or Vote("up", 1)
        stored = stored or {}
        card = stored.get("telegram_message_id")
        if card and str(stored.get("telegram_chat_id")) == str(self.chat_id):
            pointed = await self._point_to_sent(item_id, [card])
            if pointed is False:
                return False
            if pointed:
                await self._record_vote(
                    item_id, vote, card, source="like_cmd", grace=True, reason=reason,
                )
                return True
        try:
            sent = await self.application.bot.send_message(
                chat_id=self.chat_id,
                text=message,
                reply_markup=voted_buttons(item_id, vote, undo=True),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error(f"Error sending liked item {item_id}: {e}")
            return False
        await self._remember_sent(
            item_id, sent.message_id, replacement=_had_message(stored),
        )
        await self._record_vote(
            item_id, vote, sent.message_id, source="like_cmd", grace=True, reason=reason,
        )
        return True

    async def _remember_sent(
        self, item_id: str, message_id: int, replacement: bool = False,
    ) -> None:
        """Map a sent message to its item, in memory and (if wired) in the DB
        so reactions and reply-notes still resolve after a restart.
        ``replacement``: record the message only, not a delivery time (it
        stands in for an earlier message, or the reader opened it by hand)."""
        self._message_items[message_id] = item_id
        if self.mark_sent_callback:
            try:
                await self.mark_sent_callback(
                    item_id, message_id, **({"replacement": True} if replacement else {}),
                )
            except Exception as e:
                logger.warning(f"Could not persist message id for {item_id}: {e}")

    async def _record_vote(
        self,
        item_id: str,
        vote: Vote,
        message_id: int,
        source: str,
        grace: bool,
        query=None,
        reason: Optional[str] = None,
        replace: bool = False,
    ) -> None:
        """Register a vote: show it, save it (after an undo grace period for
        buttons), then ask the model to propose a reason unless ``reason``
        was given by the user. ``replace``: the reaction on this message
        changed, so what it expressed before goes once this one is saved."""
        # A vote still pending from another card of this item is superseded:
        # that card gets its buttons back, so its Undo can't act on this vote.
        pending = self._pending_feedback.get(item_id)
        other_card = bool(pending) and (
            self._card_of(pending["message_id"]) != self._card_of(message_id)
        )
        await self._cancel_vote(item_id, restore_keyboard=other_card)
        self._item_votes[item_id] = vote
        self._vote_origins[item_id] = (source, message_id)
        self._message_items[message_id] = item_id
        if query is not None:
            self._keep_labels(query)  # the edit below takes them off the message
        generation = self._vote_generation.get(item_id, 0) + 1
        self._vote_generation[item_id] = generation

        await self._set_keyboard(
            message_id, voted_buttons(item_id, vote, undo=grace), query=query
        )
        if reason:
            # The user already said why: the save carries it, no proposal.
            self._pending_reasons[item_id] = reason

        async def _save(delay: float) -> bool:
            """Write the vote. Returns True if the insert failed."""
            if delay:
                await self._grace_wait(delay)
            entry = self._pending_feedback.get(item_id)
            if entry is not None:
                # Past the undo window: reasons confirmed from now on go to the
                # DB after this write instead of into the notes snapshot.
                entry["writing"] = True
            notes = self._pending_reasons.pop(item_id, None)
            signal_id, write_failed = None, False
            if self.feedback_callback:
                try:
                    signal_id = await self.feedback_callback(
                        item_id=item_id,
                        vote=vote.vote,
                        telegram_message_id=message_id,
                        notes=notes,
                        strength=vote.strength,
                        source=source,
                        **({"replace": True} if replace else {}),
                    )
                    logger.info(
                        f"Feedback recorded: item={item_id}, vote={vote.vote}, "
                        f"strength={vote.strength}, source={source}"
                    )
                except Exception as e:
                    logger.error(f"Error recording feedback: {e}")
                    signal_id, write_failed = None, True
            if not isinstance(signal_id, int) or isinstance(signal_id, bool):
                signal_id = None
            # The row this vote created, so its reason prompt writes to
            # exactly this row (or knows there is none).
            self._vote_signals[item_id] = (generation, signal_id, write_failed)
            if not write_failed:
                self._saved_votes[item_id] = (vote, (source, message_id))
            await self._link_prompt(item_id)
            staged = self._staged_prompts.pop(item_id, None)
            if staged is not None and signal_id is not None and self.link_prompt_callback:
                # Confirmed during the undo window, so no longer tracked as
                # open: link it too, or its reason can't be edited later.
                self._linked_prompts.add(staged)
                self._background(self._write_link(item_id, signal_id, staged))
            if staged is not None and notes and write_failed:
                await self._edit_prompt(
                    staged, VOTE_UNSAVED,
                )
            self._pending_feedback.pop(item_id, None)
            if write_failed:
                await self._vote_failed(item_id, message_id, generation, buttons=grace)
            elif grace:
                # Only if this vote is still the current one when the edit is
                # sent: a newer vote's keyboard must not be overwritten.
                await self._set_keyboard(
                    message_id, voted_buttons(item_id, vote, undo=False),
                    item_id=item_id, generation=generation,
                )
            return write_failed

        if grace:
            task = asyncio.create_task(_save(VOTE_GRACE_SECONDS))
            self._pending_feedback[item_id] = {"task": task, "message_id": message_id}
        elif await _save(0):
            return  # not saved: nothing to propose a reason for

        if reason or vote.vote == "skip":
            # A skip is "not for me", nothing to explain.
            return
        # Proposals call the model (seconds). Run them off the update
        # handler so an Undo tapped meanwhile is processed in time.
        self._background(self._propose_reason(item_id, vote, message_id, generation))

    async def _vote_failed(
        self, item_id: str, message_id: int, generation: int, buttons: bool = True,
    ) -> None:
        """The vote insert failed: go back to the saved vote that counts, if
        any, drop the failed one's reason prompt and say so. ``buttons``
        gives the vote buttons back to try again; otherwise (a reaction) the
        saved vote is shown when there is one."""
        if self._vote_generation.get(item_id) != generation:
            return  # a newer vote already took over
        saved = await self._saved_vote(item_id)
        if self._vote_generation.get(item_id) != generation:
            return
        if saved:
            self._item_votes[item_id], self._vote_origins[item_id] = saved
        else:
            self._item_votes.pop(item_id, None)
            self._vote_origins.pop(item_id, None)
        await self._remove_reason_prompt(item_id)
        links = await self._links_for(item_id, message_id=message_id)
        await self._set_keyboard(
            message_id,
            (self._make_tweet_buttons if buttons else self._current_keyboard)(
                item_id, self._tweet_authors.get(item_id), **links,
            ),
            item_id=item_id, generation=generation,
        )
        try:
            await self.application.bot.send_message(
                chat_id=self.chat_id,
                text=(
                    f"⚠️ Couldn't save that vote. What counts now: {vote_label(saved[0])}. "
                    "Vote again to change it."
                    if saved else "⚠️ Couldn't save that vote. Please vote again."
                ),
                reply_to_message_id=message_id,
            )
        except Exception as e:
            logger.warning(f"Could not report failed vote for {item_id}: {e}")

    async def _saved_vote(self, item_id: str) -> Optional[tuple[Vote, tuple]]:
        """(vote, origin) of the saved vote that counts, or None. The database
        decides; if it can't be read, the last one this process saved."""
        if self.latest_vote_callback:
            try:
                return _row_vote(await self.latest_vote_callback(item_id))
            except Exception as e:
                logger.warning(f"Latest vote lookup failed for {item_id}: {e}")
        return self._saved_votes.get(item_id)

    def _card_of(self, message_id: int) -> int:
        """The item message whose keyboard ``message_id`` stands for: itself,
        or the original for an "already here" pointer."""
        return self._pointer_messages.get(message_id, message_id)

    async def _grace_wait(self, delay: float) -> None:
        """The undo window. A method so tests can end it deterministically."""
        await asyncio.sleep(delay)

    def _background(self, coro) -> asyncio.Task:
        """Run ``coro`` as a tracked background task."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _cancel_vote(self, item_id: str, restore_keyboard: bool = True) -> None:
        """Cancel a pending (unsaved) vote and clean up its reason prompt.
        ``restore_keyboard`` gives its card the vote buttons back.

        A vote whose write already started is not cancelled: the insert runs
        in a worker thread and would commit anyway, untracked. Wait for it
        instead, so whatever follows (a retraction, a new vote) sees its row.
        """
        pending = self._pending_feedback.pop(item_id, None)
        if pending and pending.get("writing"):
            await self._await_vote_write(pending["task"])
        elif pending:
            pending["task"].cancel()
        self._pending_reasons.pop(item_id, None)
        await self._remove_reason_prompt(item_id)
        if pending and restore_keyboard:
            card = pending["message_id"]
            links = await self._links_for(item_id, message_id=card)
            await self._set_keyboard(
                card, self._make_tweet_buttons(item_id, self._tweet_authors.get(item_id), **links),
            )

    async def _set_keyboard(
        self, message_id: int, markup, query=None,
        item_id: Optional[str] = None, generation: Optional[int] = None,
    ) -> None:
        """Edit a message's keyboard. Edits to one message are serialised, so
        they land in the order they were issued; with ``generation`` the edit
        is dropped if that vote is no longer current by the time it would be
        sent (a newer vote's keyboard wins). ``markup`` may be a callable,
        rendered only once it is this edit's turn (from the state then).
        For an "already here" pointer, the original's keyboard is edited."""
        message_id = self._pointer_messages.get(message_id, message_id)
        entry = self._keyboard_locks.setdefault(message_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                if generation is not None and self._vote_generation.get(item_id) != generation:
                    return
                if callable(markup):
                    markup = markup()
                try:
                    if query is not None:
                        await query.edit_message_reply_markup(reply_markup=markup)
                    else:
                        await self.application.bot.edit_message_reply_markup(
                            chat_id=self.chat_id, message_id=message_id, reply_markup=markup,
                        )
                except Exception as e:
                    logger.debug(f"Keyboard update skipped for {message_id}: {e}")
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._keyboard_locks.pop(message_id, None)

    def _current_keyboard(self, item_id: str, username: Optional[str], **labels):
        """The keyboard the item should show now: its vote (with Undo while
        the undo window is open) if voted, else the vote/author buttons."""
        vote = self._item_votes.get(item_id)
        if vote is not None:
            pending = self._pending_feedback.get(item_id)
            undo = pending is not None and not pending.get("writing")
            return voted_buttons(item_id, vote, undo=undo)
        return self._make_tweet_buttons(item_id, username, **labels)

    def _vote_is_current(self, item_id: str, generation: Optional[int]) -> bool:
        """False once the vote was undone, retracted or re-cast since ``generation``."""
        return (
            item_id in self._item_votes
            and (generation is None or self._vote_generation.get(item_id) == generation)
        )

    async def _propose_reason(
        self, item_id: str, vote: Vote, message_id: int, generation: Optional[int] = None,
    ) -> None:
        """Ask the model why the user voted this way and offer ✅ / ✏️ / skip."""
        if not self.reason_callback:
            return
        try:
            proposal = await self.reason_callback(item_id, vote.vote, vote.strength)
        except Exception as e:
            logger.warning(f"Reason proposal failed for {item_id}: {e}")
            return
        if not proposal or not self._vote_is_current(item_id, generation):
            return  # nothing proposed, or the vote changed/was undone meanwhile
        try:
            sent = await self.application.bot.send_message(
                chat_id=self.chat_id,
                text=reason_prompt_text(vote, self._escape_html(proposal)),
                reply_markup=reason_prompt_buttons(item_id, message_id),
                parse_mode="HTML",
                reply_to_message_id=message_id,
            )
        except Exception as e:
            logger.warning(f"Could not send reason prompt for {item_id}: {e}")
            return
        if not self._vote_is_current(item_id, generation) or item_id in self._item_prompts:
            # Vote changed while the prompt was in flight, or a newer prompt exists
            self._mark_prompt_closed(sent.message_id)
            try:
                await self.application.bot.delete_message(chat_id=self.chat_id, message_id=sent.message_id)
            except Exception:
                pass
            return
        self._reason_prompts[sent.message_id] = item_id
        self._item_prompts[item_id] = (sent.message_id, proposal)
        self._prompt_meta[item_id] = PromptMeta(vote, message_id, False, generation)
        await self._link_prompt(item_id)

    async def _link_prompt(self, item_id: str) -> None:
        """Persist prompt message → vote row once both exist (whichever comes
        second calls this), so a restart can recover the exact vote."""
        prompt = self._item_prompts.get(item_id)
        meta = self._prompt_meta.get(item_id)
        row = self._vote_signals.get(item_id)
        if not (prompt and meta and row and self.link_prompt_callback) or meta.adopted:
            return
        generation, signal_id, failed = row
        if failed or signal_id is None or generation != meta.generation:
            return
        if prompt[0] in self._linked_prompts:
            return
        self._linked_prompts.add(prompt[0])
        # A few retries while this process still knows the exact row: without
        # the link the prompt can't be recovered after a restart. Off the
        # caller's path (the vote save and the prompt send don't wait).
        self._background(self._write_link(item_id, signal_id, prompt[0]))

    async def _write_link(self, item_id: str, signal_id: int, prompt_id: int) -> bool:
        for attempt in range(_LINK_ATTEMPTS):
            try:
                await self.link_prompt_callback(signal_id, prompt_id)
                return True
            except Exception as e:
                if attempt + 1 == _LINK_ATTEMPTS:
                    logger.warning(
                        f"Could not link reason prompt for {item_id} after "
                        f"{_LINK_ATTEMPTS} attempts (not recoverable after a restart): {e}"
                    )
                    return False
                await self._link_retry_wait(attempt)
        return False

    async def _link_retry_wait(self, attempt: int) -> None:
        """Backoff between link attempts. A method so tests can skip it."""
        await asyncio.sleep(0.5 * 2 ** attempt)

    async def _recover_prompt(
        self, item_id: Optional[str], message, voted_message_id: Optional[int] = None,
        allow_revoted: bool = False, reply_parent: bool = False,
    ) -> Recovery:
        """Adopt a prompt this process does not track (sent before a restart).

        Prompts whose keyboard carries the voted message id were created with
        a DB link to their exact vote row, and are recovered only through it:
        no link means the vote is gone (or the link was never written), and
        a lookup error is retryable, never a guess. Legacy prompts (keyboard
        without the id) fall back to matching the latest vote by the message
        the prompt replies to, which only a button callback can see
        (``reply_parent``).
        """
        msg_id = getattr(message, "message_id", None)
        if msg_id in self._closed_prompts or self._parse_prompt_message(message) is None:
            return Recovery("ignore")
        linked = None
        if self.prompt_vote_callback and isinstance(msg_id, int):
            try:
                linked = await self.prompt_vote_callback(msg_id)
            except Exception as e:
                logger.warning(f"Prompt link lookup failed for {msg_id}: {e}")
                return Recovery("retry", item_id=item_id)
        if linked:
            if item_id is not None and linked.get("item_id") != item_id:
                return Recovery("ignore")  # keyboard and link disagree: touch nothing
            item_id = linked.get("item_id")
        elif voted_message_id is not None and self.prompt_vote_callback:
            # A linking-era prompt without its link: the row was deleted (vote
            # retracted/undone) or the link never written. Don't guess.
            return Recovery("expired", text=PROMPT_LOST,
                            item_id=item_id)
        elif voted_message_id is None and not reply_parent:
            return Recovery("unprovable", item_id=item_id)
        if not item_id:
            return Recovery("ignore")
        if item_id in self._item_prompts:
            # An older prompt: a newer prompt owns this item now
            return Recovery("expired", text=PROMPT_OUTDATED, item_id=item_id)
        if not allow_revoted:
            # Voted again since this prompt was sent: seen by this process,
            # or (linked) a newer vote row in the DB from before the restart.
            if item_id in self._item_votes or (linked and not linked.get("is_latest", True)):
                return Recovery("expired", text=VOTE_CHANGED, item_id=item_id)
        prompt = self._adopt_reason_prompt(
            item_id, message, voted_message_id,
            signal_id=linked.get("id") if linked else None,
        )
        if prompt is None:
            return Recovery("ignore")
        return Recovery("adopted", prompt=prompt, item_id=item_id)

    def _adopt_reason_prompt(
        self, item_id: str, message, voted_message_id: Optional[int] = None,
        signal_id: Optional[int] = None,
    ) -> Optional[tuple[int, str]]:
        """Re-register a prompt the bot no longer tracks (e.g. sent before a restart).

        The prompt message itself carries the vote label and the proposal, so
        ✅ and ✏️ keep working without in-memory state. The voted message is
        the one the prompt replies to when Telegram includes it (callbacks),
        else the id carried in the keyboard (typed replies).
        """
        parsed = self._parse_prompt_message(message)
        if not parsed:
            # Inaccessible, or no longer a prompt (already confirmed/skipped)
            logger.info(f"Reason prompt for {item_id} not tracked and not parseable")
            return None
        vote, proposal = parsed
        parent = getattr(message, "reply_to_message", None)
        parent_id = getattr(parent, "message_id", None)
        if not isinstance(parent_id, int):
            parent_id = voted_message_id
        prompt = (message.message_id, proposal)
        self._item_prompts[item_id] = prompt
        self._reason_prompts[message.message_id] = item_id
        self._prompt_meta[item_id] = PromptMeta(
            vote, parent_id if isinstance(parent_id, int) else None, adopted=True,
            signal_id=signal_id,
        )
        return prompt

    @staticmethod
    def _parse_prompt_message(message) -> Optional[tuple[Vote, str]]:
        text = getattr(message, "text", None) if message is not None else None
        return parse_reason_prompt(text if isinstance(text, str) else None)

    def _mark_prompt_closed(self, message_id: Optional[int]) -> None:
        """Remember a closed prompt so a callback queued before it closed
        (still carrying the open text) can't recover and reopen it."""
        if message_id is None:
            return
        self._closed_prompts[message_id] = None
        while len(self._closed_prompts) > _CLOSED_PROMPTS_KEPT:
            self._closed_prompts.pop(next(iter(self._closed_prompts)))

    async def _edit_prompt(self, message_id: int, text: str) -> None:
        """Edits run one at a time, in call order, so a "didn't save" edit
        can't be overtaken by an earlier ✅ still on its way."""
        try:
            async with self._prompt_edit_lock:
                await self.application.bot.edit_message_text(
                    chat_id=self.chat_id, message_id=message_id, text=text, parse_mode="HTML",
                )
        except Exception as e:
            logger.debug(f"Reason prompt edit skipped: {e}")

    async def _expire_reason_prompt(self, query, text: str) -> None:
        self._mark_prompt_closed(getattr(query.message, "message_id", None))
        try:
            await query.edit_message_text(text)
        except Exception as e:
            logger.debug(f"Reason prompt expire skipped: {e}")

    async def _confirm_reason(self, item_id: str, reason: str) -> str:
        """Store a confirmed/typed reason on the vote its prompt was for.

        Returns "saved" (written), "pending" (rides the vote's pending save;
        withdrawn if that vote is undone or fails to insert), "stale"
        (that vote is gone, replaced, unsaved or can't be identified; the
        prompt says so) or "error" (the write failed; the prompt stays open
        for a retry).
        """
        reason = reason.strip()
        meta = self._prompt_meta.get(item_id)
        if meta is None:
            meta = PromptMeta(self._item_votes.get(item_id) or Vote("up", 1), None, False)
        status = "stale"
        pending = self._pending_feedback.get(item_id)
        if pending is not None and pending.get("writing"):
            # The vote write is in flight and has already read its notes:
            # let it land, then attach the reason to the stored row.
            await self._await_vote_write(pending["task"])
            pending = None
        prompt = self._item_prompts.get(item_id)
        if pending is not None:
            # Undo window: the save will carry it. An adopted prompt predates
            # any vote of this process, so it never feeds a pending save.
            if not meta.adopted:
                self._pending_reasons[item_id] = reason
                if prompt:
                    self._staged_prompts[item_id] = prompt[0]  # re-edited if the insert fails
                status = "pending"
        elif meta.adopted and meta.signal_id is not None and self.reason_confirm_callback:
            # Recovered through the DB link: exactly the row it was for, and
            # only while it is still the item's latest vote (checked at write
            # time: a newer vote may have come from elsewhere since adoption).
            try:
                ok = await self.reason_confirm_callback(
                    item_id, reason, signal_id=meta.signal_id, require_latest=True,
                )
                status = "saved" if ok else "stale"
            except Exception as e:
                logger.error(f"Error saving reason for {item_id}: {e}")
                return "error"
        elif meta.adopted and meta.voted_message_id is None:
            pass  # recovered without its voted message: can't prove which vote
        elif self.reason_confirm_callback:
            saved_row = self._vote_signals.get(item_id)
            if not meta.adopted and meta.generation is not None:
                # A live prompt: only the row its own vote inserted will do.
                # No id (insert failed or returned nothing) → can't verify.
                ok_row = (
                    saved_row is not None and saved_row[0] == meta.generation
                    and not saved_row[2] and saved_row[1] is not None
                )
                kwargs = {"signal_id": saved_row[1]} if ok_row else None
            else:
                kwargs = {
                    "vote": meta.vote.vote,
                    "strength": meta.vote.strength,
                    "message_id": meta.voted_message_id,
                }
            if kwargs is not None:  # None: the vote's insert failed, nothing to attach to
                try:
                    ok = await self.reason_confirm_callback(item_id, reason, **kwargs)
                    status = "saved" if ok else "stale"
                except Exception as e:
                    logger.error(f"Error saving reason for {item_id}: {e}")
                    return "error"  # keep every prompt map intact for a retry
        if status == "stale":
            logger.info(f"Reason for {item_id} not saved: its vote is gone, changed or unverifiable")
        # Outcome known: clear the prompt state together
        self._prompt_meta.pop(item_id, None)
        prompt = self._item_prompts.pop(item_id, None)
        if prompt:
            self._reason_prompts.pop(prompt[0], None)
            self._mark_prompt_closed(prompt[0])
            await self._edit_prompt(
                prompt[0],
                reason_done_text(meta.vote, self._escape_html(reason))
                if status in ("saved", "pending") else VOTE_GONE,
            )
        return status

    async def _edit_closed_reason(self, message_id: int, reason: str) -> Optional[str]:
        """A reply to a reason prompt that is already closed: replace the
        reason on the vote it was for.

        Returns the answer for the user, or None if the message is not tied
        to a vote. Only the undo window's pending save or the DB link
        identify the vote; without either nothing is written.
        """
        for item_id, staged in self._staged_prompts.items():
            pending = self._pending_feedback.get(item_id)
            if staged == message_id and pending is not None and not pending.get("writing"):
                return await self._edit_staged_reason(item_id, pending, message_id, reason)

        linked = None
        if self.prompt_vote_callback:
            try:
                linked = await self.prompt_vote_callback(message_id)
            except Exception as e:
                logger.warning(f"Prompt link lookup failed for {message_id}: {e}")
                # It may be a reason prompt: don't let it become a note
                return LOOKUP_FAILED
        if not linked:
            return None

        item_id = linked["item_id"]
        if item_id in self._pending_feedback or not linked.get("is_latest", True):
            return VOTE_CHANGED
        try:
            ok = await self.reason_confirm_callback(
                item_id, reason, signal_id=linked["id"], require_latest=True,
            ) if self.reason_confirm_callback else False
        except Exception as e:
            logger.error(f"Error updating reason for {item_id}: {e}")
            return "⚠️ Couldn't save the reason. Reply again to retry."
        if not ok:
            return VOTE_CHANGED
        vote = Vote(linked.get("value") or "up", linked.get("strength") or 1)
        await self._edit_prompt(message_id, reason_done_text(vote, self._escape_html(reason)))
        return "✅ Reason updated."

    async def _edit_staged_reason(
        self, item_id: str, pending: dict, message_id: int, reason: str,
    ) -> str:
        """Replace a reason that still rides its vote's pending save, and
        report what became of that save if it ran during the prompt edit."""
        generation = self._vote_generation.get(item_id)
        vote = self._item_votes.get(item_id) or Vote("up", 1)
        self._pending_reasons[item_id] = reason
        await self._edit_prompt(message_id, reason_done_text(vote, self._escape_html(reason)))
        if pending.get("writing"):
            await self._await_vote_write(pending["task"])
            row = self._vote_signals.get(item_id)
            if row is None or row[0] != generation:
                return VOTE_CHANGED
            return VOTE_UNSAVED if row[2] else "✅ Reason updated."
        if self._pending_feedback.get(item_id) is not pending:
            return VOTE_CHANGED  # undone or re-cast meanwhile
        return "✅ Reason updated; it's saved with your vote once the undo window closes."

    @staticmethod
    async def _await_vote_write(task: asyncio.Task) -> None:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not task.cancelled() or (current is not None and current.cancelling()):
                raise  # we were cancelled, not (only) the write
        except Exception:
            pass  # the save logs its own failure; the DB check decides

    async def _remove_reason_prompt(self, item_id: str) -> None:
        self._prompt_meta.pop(item_id, None)
        staged = self._staged_prompts.pop(item_id, None)
        if staged is not None:
            # Its reason rode the vote being cancelled: take the ✅ away
            try:
                await self.application.bot.delete_message(chat_id=self.chat_id, message_id=staged)
            except Exception as e:
                logger.debug(f"Staged prompt delete skipped: {e}")
        prompt = self._item_prompts.pop(item_id, None)
        if not prompt:
            return
        self._reason_prompts.pop(prompt[0], None)
        self._mark_prompt_closed(prompt[0])
        try:
            await self.application.bot.delete_message(
                chat_id=self.chat_id, message_id=prompt[0],
            )
        except Exception as e:
            logger.debug(f"Reason prompt delete skipped: {e}")

    async def _handle_meh(self, query, data: str) -> None:
        """Mark every unvoted, unopened item of a run as skipped."""
        if not self.meh_callback:
            return
        try:
            _, since_ts, until_ts = data.split(":")
            since = datetime.fromtimestamp(int(since_ts), tz=timezone.utc)
            until = datetime.fromtimestamp(int(until_ts), tz=timezone.utc)
        except ValueError:
            logger.warning(f"Bad meh callback: {data}")
            return
        try:
            count = await self.meh_callback(since, until)
        except Exception as e:
            logger.error(f"Meh failed: {e}", exc_info=True)
            await query.edit_message_text("Could not mark the rest; try again later.")
            return
        if count:
            text = f"😐 Marked {count} unvoted item{'s' if count != 1 else ''} as skipped. A vote on any of them still overrides it."
        else:
            text = "Nothing left to mark: every item in this run already has a vote or was opened."
        await query.edit_message_text(text)

    async def _handle_reaction(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Emoji reactions on sent items: 🔥/👍/👎 vote, removal retracts."""
        mr = update.message_reaction
        if mr is None or str(mr.chat.id) != str(self.chat_id):
            return
        try:
            item_id = await self._item_for_message(mr.message_id)
        except Exception as e:
            logger.warning(f"Message lookup failed for {mr.message_id}, reaction ignored: {e}")
            return
        if not item_id:
            return
        vote, retracted = vote_from_reactions(mr.new_reaction, mr.old_reaction)
        before = vote_from_reaction_set(mr.old_reaction)
        if vote == before:
            return  # e.g. an unrelated emoji next to a 👍 that was there already
        if retracted:
            await self._retract_reaction(item_id, mr.message_id)
            return
        if before is None and vote == self._item_votes.get(item_id):
            return  # says what the item's vote already says
        # A changed reaction is always recorded, even when it matches a vote
        # cast elsewhere: its old row must not outlive what it now shows.
        await self._record_vote(
            item_id, vote, mr.message_id, source="reaction", grace=False,
            replace=before is not None,
        )

    async def _retract_reaction(self, item_id: str, message_id: int) -> None:
        """A vote reaction was removed from ``message_id``: take back the vote
        it cast, and only that one, then show whichever vote counts now."""
        pending = self._pending_feedback.get(item_id)
        if pending and pending.get("writing"):
            # Let it land, so the vote read back below is the latest
            await self._await_vote_write(pending["task"])
        result: dict = {}
        if self.retract_vote_callback:
            try:
                result = await self.retract_vote_callback(item_id, message_id)
            except Exception as e:
                logger.error(f"Error retracting vote for {item_id}: {e}")
                await self._notify(
                    "⚠️ Couldn't confirm that vote was taken back. "
                    "Add the reaction and remove it again to retry."
                )
                return
        latest = _row_vote(result.get("latest"))
        if latest:
            self._saved_votes[item_id] = latest
        else:
            self._saved_votes.pop(item_id, None)
        if item_id in self._pending_feedback:
            return  # a button vote inside its undo window is what shows
        origin = self._vote_origins.get(item_id)
        if origin != ("reaction", message_id) and (origin or not result.get("removed")):
            logger.info(f"Reaction removed, vote on {item_id} came from elsewhere: kept")
            return
        await self._cancel_vote(item_id, restore_keyboard=False)  # closes its reason prompt
        self._vote_generation[item_id] = self._vote_generation.get(item_id, 0) + 1
        if latest:
            self._item_votes[item_id], self._vote_origins[item_id] = latest
        else:
            self._item_votes.pop(item_id, None)
            self._vote_origins.pop(item_id, None)
        links = await self._links_for(item_id, message_id=message_id)
        await self._set_keyboard(
            message_id,
            lambda: self._current_keyboard(item_id, self._tweet_authors.get(item_id), **links),
        )
        logger.info(f"Reaction removed → vote retracted: item={item_id}")

    async def resolve_open(self, item_id: str) -> Optional[str]:
        """Used by the redirect endpoint: record the open, return the real URL."""
        if not self.open_callback:
            return None
        return await self.open_callback(item_id)
