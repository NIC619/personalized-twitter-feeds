"""Tests for TelegramCurator."""

import asyncio
import pytest
import telegram.error

from src.bot.feedback import PromptMeta
from src.telegram_bot import DigestRun, TelegramCurator


@pytest.fixture
def bot():
    """TelegramCurator without initializing the real Application."""
    return TelegramCurator(bot_token="fake:token", chat_id="12345")


# --- _escape_html ---

class TestEscapeHtml:
    def test_ampersand(self):
        assert TelegramCurator._escape_html("A & B") == "A &amp; B"

    def test_less_than(self):
        assert TelegramCurator._escape_html("a < b") == "a &lt; b"

    def test_greater_than(self):
        assert TelegramCurator._escape_html("a > b") == "a &gt; b"

    def test_all_together(self):
        assert TelegramCurator._escape_html("<b>A & B</b>") == "&lt;b&gt;A &amp; B&lt;/b&gt;"

    def test_no_special_chars(self):
        assert TelegramCurator._escape_html("hello world") == "hello world"


# --- _format_number ---

class TestFormatNumber:
    def test_small_number(self):
        assert TelegramCurator._format_number(42) == "42"

    def test_zero(self):
        assert TelegramCurator._format_number(0) == "0"

    def test_thousands(self):
        assert TelegramCurator._format_number(1500) == "1.5K"

    def test_exact_thousand(self):
        assert TelegramCurator._format_number(1000) == "1.0K"

    def test_millions(self):
        assert TelegramCurator._format_number(2_500_000) == "2.5M"

    def test_exact_million(self):
        assert TelegramCurator._format_number(1_000_000) == "1.0M"

    def test_below_thousand(self):
        assert TelegramCurator._format_number(999) == "999"


# --- _format_tweet_message ---

class TestFormatTweetMessage:
    def test_basic_formatting(self, bot, sample_tweet):
        msg = bot._format_tweet_message(sample_tweet)

        assert "<b>Score:</b>" not in msg
        assert "@vitalikbuterin" in msg
        assert "View Tweet" in msg
        assert "New EIP proposal" in msg

    def test_html_escaping_in_text(self, bot):
        tweet = {
            "item_id": "1",
            "author_username": "test",
            "text": "x < y & y > z",
            "url": "https://twitter.com/test/status/1",
            "metrics": {"likes": 0, "retweets": 0, "replies": 0},
        }
        msg = bot._format_tweet_message(tweet)
        assert "x &lt; y &amp; y &gt; z" in msg

    def test_metric_display(self, bot, sample_tweet):
        msg = bot._format_tweet_message(sample_tweet)
        # 500 likes → "500", 120 retweets → "120", 45 replies → "45"
        assert "500" in msg
        assert "120" in msg
        assert "45" in msg

    def test_large_metric_formatting(self, bot):
        tweet = {
            "item_id": "1",
            "author_username": "test",
            "text": "hi",
            "url": "https://twitter.com/test/status/1",
            "metrics": {"likes": 15000, "retweets": 2_000_000, "replies": 50},
        }
        msg = bot._format_tweet_message(tweet)
        assert "15.0K" in msg
        assert "2.0M" in msg

    def test_quoted_tweet_displayed(self, bot, sample_quote_tweet):
        msg = bot._format_tweet_message(sample_quote_tweet)

        assert "┃" in msg
        assert "@vitalikbuterin" in msg
        assert "blob fee market" in msg
        assert "This is a great analysis!" in msg

    def test_no_quoted_tweet_no_quote_block(self, bot, sample_tweet):
        msg = bot._format_tweet_message(sample_tweet)

        assert "┃" not in msg

    def test_quoted_tweet_html_escaped(self, bot):
        tweet = {
            "item_id": "1",
            "author_username": "test",
            "text": "Quote this",
            "url": "https://twitter.com/test/status/1",
            "metrics": {"likes": 0, "retweets": 0, "replies": 0},
            "quoted_tweet": {
                "author_username": "original",
                "author_name": "Original",
                "text": "x < y & y > z",
                "item_id": "2",
            },
        }
        msg = bot._format_tweet_message(tweet)
        assert "x &lt; y &amp; y &gt; z" in msg

    def test_quoted_tweet_multiline_all_prefixed(self, bot):
        tweet = {
            "item_id": "1",
            "author_username": "test",
            "text": "Interesting",
            "url": "https://twitter.com/test/status/1",
            "metrics": {"likes": 0, "retweets": 0, "replies": 0},
            "quoted_tweet": {
                "author_username": "original",
                "author_name": "Original",
                "text": "Line one\nLine two\nLine three",
                "item_id": "2",
            },
        }
        msg = bot._format_tweet_message(tweet)
        assert "┃ Line one\n┃ Line two\n┃ Line three" in msg

    def test_score_and_reason_omitted(self, bot):
        tweet = {
            "item_id": "1",
            "author_username": "test",
            "text": "hello",
            "url": "https://twitter.com/test/status/1",
            "metrics": {},
            "filter_score": 88,
            "filter_reason": "Relevant EIP discussion",
        }
        msg = bot._format_tweet_message(tweet)
        assert "88/100" not in msg
        assert "Relevant EIP discussion" not in msg


# --- _format_stats_message ---

class TestFormatStatsMessage:
    def _make_stats(self, n):
        """Generate n dummy author stat entries."""
        return [
            {
                "author_username": f"author{i}",
                "up": i + 1,
                "down": 1,
                "weighted_up": float(i + 1),
                "weighted_down": 1.0,
                "weighted_score": (i + 1) / (i + 2),
                "avg_filter_score": 70.0 + i,
                "total_votes": i + 2,
                "is_favorite": i == 0,
                "is_muted": i == 1,
            }
            for i in range(n)
        ]

    def test_single_page(self):
        stats = self._make_stats(3)
        msg = TelegramCurator._format_stats_message(stats, page=1, per_page=15)

        assert "Page 1/1" in msg
        assert "<pre>" in msg
        assert "author0" in msg
        assert "author2" in msg

    def test_pagination(self):
        stats = self._make_stats(20)
        msg = TelegramCurator._format_stats_message(stats, page=2, per_page=10)

        assert "Page 2/2" in msg
        assert "author10" in msg
        assert "author0" not in msg

    def test_favorite_star_prefix(self):
        stats = self._make_stats(1)
        msg = TelegramCurator._format_stats_message(stats, page=1)
        assert "\u2b50" in msg  # star emoji

    def test_muted_icon_prefix(self):
        stats = self._make_stats(2)
        msg = TelegramCurator._format_stats_message(stats, page=1)
        assert "\U0001f507" in msg  # muted speaker emoji

    def test_total_votes_shown(self):
        stats = self._make_stats(2)
        total = sum(s["total_votes"] for s in stats)
        msg = TelegramCurator._format_stats_message(stats)
        assert f"Total votes: {total}" in msg


# --- _make_tweet_buttons ---

class TestMakeTweetButtons:
    def test_default_layout(self):
        markup = TelegramCurator._make_tweet_buttons("tweet123", "alice")

        rows = markup.inline_keyboard
        assert len(rows) == 2
        # Row 1: strong like, like, dislike
        assert rows[0][0].callback_data == "vote:tweet123:up:2"
        assert rows[0][1].callback_data == "vote:tweet123:up:1"
        assert rows[0][2].callback_data == "vote:tweet123:down:1"
        # Row 2: fav, mute
        assert rows[1][0].callback_data == "fav:alice:tweet123"
        assert rows[1][1].callback_data == "mute:alice:tweet123"

    def test_custom_labels(self):
        markup = TelegramCurator._make_tweet_buttons(
            "t1", "bob", fav_label="Starred", mute_label="Silenced"
        )

        rows = markup.inline_keyboard
        assert rows[1][0].text == "Starred"
        assert rows[1][1].text == "Silenced"

    def test_no_author_row_for_blog_posts(self):
        markup = TelegramCurator._make_tweet_buttons("blog_x", None)
        assert len(markup.inline_keyboard) == 1


# --- _extract_username ---

class TestExtractUsername:
    def test_plain_username(self):
        assert TelegramCurator._extract_username("vitalikbuterin") == "vitalikbuterin"

    def test_at_mention(self):
        assert TelegramCurator._extract_username("@VitalikButerin") == "vitalikbuterin"

    def test_twitter_profile_url(self):
        assert TelegramCurator._extract_username("https://twitter.com/VitalikButerin") == "vitalikbuterin"

    def test_x_profile_url(self):
        assert TelegramCurator._extract_username("https://x.com/elaboratequery") == "elaboratequery"

    def test_tweet_url(self):
        assert TelegramCurator._extract_username("https://twitter.com/alice/status/123456789") == "alice"

    def test_x_tweet_url(self):
        assert TelegramCurator._extract_username("https://x.com/Bob_dev/status/987654321") == "bob_dev"

    def test_www_prefix(self):
        assert TelegramCurator._extract_username("https://www.twitter.com/carol") == "carol"

    def test_uppercase_normalized(self):
        assert TelegramCurator._extract_username("ALICE") == "alice"

    @pytest.mark.parametrize("arg", [
        "https://x.com/alice/",
        "https://x.com/Alice/status/123/photo/1",
        "https://twitter.com/alice/status/123?s=20#m",
        "HTTPS://X.COM/alice",
    ])
    def test_profile_and_tweet_url_shapes(self, arg):
        assert TelegramCurator._extract_username(arg) == "alice"

    def test_mobile_and_query(self):
        assert TelegramCurator._extract_username("https://mobile.X.com/Dan_R?s=20") == "dan_r"

    @pytest.mark.parametrize("arg", [
        "https://x.com/i/status/123",
        "https://twitter.com/i/web/status/123",
        "https://x.com/home",
        "https://x.com/search?q=eth",
        "https://x.com/",
        "@",
        "not-a-handle",
        "abcdefghijklmnop",  # 16 chars
        "ünï",
        "\u212aate",  # Kelvin sign lowercases to "k"
        "https://x.com/alice/status/nope",
        "https://x.com/alice/likes",
        "https://x.com/jobs",
        "https://x.com/Premium/",
        "https://x.com",
    ])
    def test_rejects_non_handles(self, arg):
        assert TelegramCurator._extract_username(arg) is None


# --- _extract_item_id ---

class TestExtractTweetId:
    def test_twitter_url(self):
        assert TelegramCurator._extract_item_id(
            "https://twitter.com/alice/status/123456789"
        ) == "123456789"

    def test_x_url(self):
        assert TelegramCurator._extract_item_id(
            "https://x.com/bob_dev/status/987654321"
        ) == "987654321"

    def test_www_prefix(self):
        assert TelegramCurator._extract_item_id(
            "https://www.twitter.com/alice/status/111"
        ) == "111"

    def test_raw_numeric_id(self):
        assert TelegramCurator._extract_item_id("123456789") == "123456789"

    def test_invalid_input_returns_none(self):
        assert TelegramCurator._extract_item_id("not_a_tweet") is None

    def test_profile_url_returns_none(self):
        assert TelegramCurator._extract_item_id("https://twitter.com/alice") is None

    def test_empty_string_returns_none(self):
        assert TelegramCurator._extract_item_id("") is None


# --- vote flow ---

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.feedback_flow import Vote


def _query(data, message_id=100, chat_id=12345):
    query = AsyncMock()
    query.data = data
    query.message.message_id = message_id
    query.message.chat_id = chat_id
    query.answer = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    query.edit_message_text = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    return update, query


def _gate_vote_flow(bot, result=None):
    """Control the undo window and the vote write explicitly.

    Returns (grace, entered, release): set ``grace`` to end the undo window;
    ``entered`` is set once the write starts; set ``release`` to let it
    finish with ``result`` (returned, or raised if an exception).
    """
    grace, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def grace_wait(delay):
        await grace.wait()

    async def write(**kw):
        entered.set()
        await release.wait()
        if isinstance(result, BaseException):
            raise result
        return result

    bot._grace_wait = grace_wait
    bot.feedback_callback.side_effect = write
    return grace, entered, release


@pytest.fixture
def vote_bot():
    bot = TelegramCurator(
        bot_token="fake:token",
        chat_id="12345",
        feedback_callback=AsyncMock(),
        reason_callback=AsyncMock(return_value="deep dive on preconfs"),
        reason_confirm_callback=AsyncMock(return_value=True),
        retract_vote_callback=AsyncMock(return_value={"removed": 1, "latest": None}),
        note_callback=AsyncMock(),
        lookup_message_callback=AsyncMock(return_value=None),
    )
    bot.application = MagicMock()
    bot.application.bot = AsyncMock()
    bot.application.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=555)
    )
    bot._tweet_authors["42"] = "alice"
    return bot


async def _settle(bot):
    """Let the bot's background tasks (reason proposals) finish."""
    import asyncio
    if bot._tasks:
        await asyncio.gather(*list(bot._tasks), return_exceptions=True)


class TestVoteButtons:
    @pytest.mark.asyncio
    async def test_vote_shows_undo_schedules_save_and_proposes_reason(self, vote_bot):
        update, query = _query("vote:42:up:2")

        await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.reason_callback.assert_not_awaited()  # proposal runs in the background
        await _settle(vote_bot)

        vote_bot.feedback_callback.assert_not_awaited()  # grace period
        row = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard[0]
        assert row[0].text == "🔥"
        assert row[1].callback_data == "undo:42"
        assert "42" in vote_bot._pending_feedback

        vote_bot.reason_callback.assert_awaited_once_with("42", "up", 2)
        kwargs = vote_bot.application.bot.send_message.call_args[1]
        assert "deep dive on preconfs" in kwargs["text"]
        assert kwargs["reply_to_message_id"] == 100
        assert vote_bot._reason_prompts[555] == "42"

        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_undo_during_slow_proposal_is_not_blocked(self, vote_bot):
        import asyncio
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_reason(*_):
            started.set()
            await release.wait()
            return "late guess"
        vote_bot.reason_callback = AsyncMock(side_effect=slow_reason)

        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await started.wait()
        update2, _ = _query("undo:42")
        await vote_bot._handle_feedback(update2, MagicMock())  # returns while proposal still runs
        assert "42" not in vote_bot._pending_feedback
        release.set()
        await _settle(vote_bot)
        # The late proposal is dropped: no prompt for an undone vote
        vote_bot.application.bot.send_message.assert_not_awaited()
        vote_bot.feedback_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_undo_then_same_vote_drops_stale_proposal(self, vote_bot):
        import asyncio
        gate = asyncio.Event()
        calls = 0

        async def reason(*_):
            nonlocal calls
            calls += 1
            if calls == 1:
                await gate.wait()
                return "stale guess"
            return "fresh guess"
        vote_bot.reason_callback = AsyncMock(side_effect=reason)

        u1, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(u1, MagicMock())
        await asyncio.sleep(0)
        u2, _ = _query("undo:42")
        await vote_bot._handle_feedback(u2, MagicMock())
        u3, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(u3, MagicMock())
        gate.set()
        await _settle(vote_bot)

        texts = [c[1]["text"] for c in vote_bot.application.bot.send_message.call_args_list]
        assert any("fresh guess" in t for t in texts)
        assert not any("stale guess" in t for t in texts)
        assert vote_bot._item_prompts["42"][1] == "fresh guess"
        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_liked_item_message_id_is_persisted(self, vote_bot):
        vote_bot.mark_sent_callback = AsyncMock()
        assert await vote_bot._send_liked_item("42", "hello")
        vote_bot.mark_sent_callback.assert_awaited_once_with("42", 555)
        assert vote_bot._message_items[555] == "42"
        vote_bot._pending_feedback["42"]["task"].cancel()
        await _settle(vote_bot)

    @pytest.mark.asyncio
    async def test_liked_item_with_reason_skips_proposal(self, vote_bot):
        assert await vote_bot._send_liked_item("42", "hello", reason="great read")
        await _settle(vote_bot)
        vote_bot.reason_callback.assert_not_awaited()
        assert vote_bot._pending_reasons["42"] == "great read"
        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_undo_cancels_vote_and_deletes_prompt(self, vote_bot):
        update, _ = _query("vote:42:down:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)

        update2, query2 = _query("undo:42")
        await vote_bot._handle_feedback(update2, MagicMock())

        assert "42" not in vote_bot._pending_feedback
        assert "42" not in vote_bot._item_prompts
        vote_bot.application.bot.delete_message.assert_awaited_once()
        rows = query2.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[0][1].callback_data == "vote:42:up:1"
        vote_bot.feedback_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reason_ok_before_save_is_carried_into_save(self, vote_bot):
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)

        ok_update, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(ok_update, MagicMock())

        # Not saved yet, so the reason is parked for the delayed save
        assert vote_bot._pending_reasons["42"] == "deep dive on preconfs"
        vote_bot.reason_confirm_callback.assert_not_awaited()
        vote_bot.application.bot.edit_message_text.assert_awaited_once()
        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_reason_ok_after_save_updates_db(self, vote_bot):
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        vote_bot._item_votes["42"] = Vote("up", 1)

        ok_update, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(ok_update, MagicMock())

        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "guess", vote="up", strength=1, message_id=None,
        )
        assert 555 not in vote_bot._reason_prompts

    @pytest.mark.asyncio
    async def test_reason_ok_after_restart_reads_prompt_message(self, vote_bot):
        # No in-memory prompt state: the bot restarted since the prompt was sent
        ok_update, query = _query("rsn_ok:42", message_id=555)
        query.message.text = "🔥 Loved because: reality check on quantum rumors?"
        query.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(ok_update, MagicMock())

        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "reality check on quantum rumors", vote="up", strength=2, message_id=100,
        )
        text = vote_bot.application.bot.edit_message_text.call_args[1]["text"]
        assert text.startswith("🔥 ✅")
        assert "42" not in vote_bot._item_prompts and 555 not in vote_bot._reason_prompts

    @pytest.mark.asyncio
    async def test_reason_edit_after_restart_accepts_reply(self, vote_bot):
        edit_update, query = _query("rsn_edit:42", message_id=555)
        query.message.text = "👍 Liked because: guess?"
        query.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(edit_update, MagicMock())

        msg = MagicMock()
        msg.text = "my own words"
        msg.chat_id = 12345
        msg.reply_to_message = SimpleNamespace(message_id=555)
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg

        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "my own words", vote="up", strength=1, message_id=100,
        )

    @pytest.mark.asyncio
    async def test_adopted_ok_reports_when_vote_gone_or_changed(self, vote_bot):
        vote_bot.reason_confirm_callback.return_value = False
        ok_update, query = _query("rsn_ok:42", message_id=555)
        query.message.text = "👍 Liked because: guess?"
        query.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(ok_update, MagicMock())

        text = vote_bot.application.bot.edit_message_text.call_args[1]["text"]
        assert "not saved" in text and "✅" not in text

    @pytest.mark.asyncio
    async def test_typed_reply_reports_when_vote_gone(self, vote_bot):
        vote_bot.reason_confirm_callback.return_value = False
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        msg = MagicMock()
        msg.text = "mine"
        msg.reply_to_message = SimpleNamespace(message_id=555)
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg

        assert await vote_bot._handle_text_signals(update)
        assert "not saved" in msg.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_old_prompt_after_new_vote_is_rejected(self, vote_bot):
        # After a restart the user votes again (pending), then taps the old prompt
        update, _ = _query("vote:42:down:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        vote_bot._item_prompts.clear(); vote_bot._reason_prompts.clear()
        vote_bot._prompt_meta.clear()  # new prompt not yet arrived

        ok_update, query = _query("rsn_ok:42", message_id=900)
        query.message.text = "👍 Liked because: old guess?"
        await vote_bot._handle_feedback(ok_update, MagicMock())

        assert "42" not in vote_bot._pending_reasons
        vote_bot.reason_confirm_callback.assert_not_awaited()
        assert "changed" in query.edit_message_text.call_args[0][0]
        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["rsn_ok", "rsn_skip"])
    async def test_old_keyboard_does_not_touch_tracked_prompt(self, vote_bot, action):
        vote_bot._item_prompts["42"] = (555, "new guess")
        vote_bot._reason_prompts[555] = "42"

        update, query = _query(f"{action}:42", message_id=444)
        query.message.text = "👍 Liked because: old guess?"
        await vote_bot._handle_feedback(update, MagicMock())

        vote_bot.reason_confirm_callback.assert_not_awaited()
        vote_bot.application.bot.edit_message_text.assert_not_awaited()
        assert vote_bot._item_prompts["42"] == (555, "new guess")
        assert "Outdated" in query.edit_message_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_confirmed_message_is_not_readopted(self, vote_bot):
        update, query = _query("rsn_ok:42", message_id=555)
        query.message.text = "🔥 ✅ tuned out because: timing"
        await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.reason_confirm_callback.assert_not_awaited()
        assert "42" not in vote_bot._item_prompts

    @pytest.mark.asyncio
    async def test_confirm_clears_meta_when_vote_in_memory(self, vote_bot):
        vote_bot._item_votes["42"] = Vote("up", 1)
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        vote_bot._prompt_meta["42"] = PromptMeta(Vote("up", 1), 100, False)
        update, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(update, MagicMock())
        assert "42" not in vote_bot._prompt_meta

    @pytest.mark.asyncio
    async def test_adopted_without_voted_message_is_not_saved(self, vote_bot):
        ok_update, query = _query("rsn_ok:42", message_id=555)
        query.message.text = "👍 Liked because: guess?"
        query.message.reply_to_message = None
        await vote_bot._handle_feedback(ok_update, MagicMock())

        vote_bot.reason_confirm_callback.assert_not_awaited()
        text = vote_bot.application.bot.edit_message_text.call_args[1]["text"]
        assert "not saved" in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["rsn_ok", "rsn_skip", "rsn_edit"])
    @pytest.mark.parametrize("voted_again", [False, True])
    async def test_delayed_callback_on_completed_message_is_ignored(
        self, vote_bot, action, voted_again,
    ):
        if voted_again:
            vote_bot._item_votes["42"] = Vote("up", 2)
        update, query = _query(f"{action}:42", message_id=555)
        query.message.text = "🔥 ✅ tuned out because: timing"
        await vote_bot._handle_feedback(update, MagicMock())

        query.edit_message_text.assert_not_awaited()
        vote_bot.application.bot.edit_message_text.assert_not_awaited()
        vote_bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_save_error_keeps_prompt_for_retry(self, vote_bot):
        vote_bot.reason_confirm_callback.side_effect = [RuntimeError("db down"), True]
        vote_bot._item_votes["42"] = Vote("up", 1)
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        vote_bot._prompt_meta["42"] = PromptMeta(Vote("up", 1), 100, False)

        update, query = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(update, MagicMock())

        assert "try again" in query.message.reply_text.call_args[0][0]
        vote_bot.application.bot.edit_message_text.assert_not_awaited()
        assert vote_bot._item_prompts["42"] == (555, "guess")
        assert vote_bot._reason_prompts[555] == "42" and "42" in vote_bot._prompt_meta

        update2, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(update2, MagicMock())
        text = vote_bot.application.bot.edit_message_text.call_args[1]["text"]
        assert "✅" in text and "42" not in vote_bot._item_prompts

    @pytest.mark.asyncio
    async def test_typed_reply_reports_save_error(self, vote_bot):
        vote_bot.reason_confirm_callback.side_effect = RuntimeError("db down")
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        msg = MagicMock()
        msg.text = "mine"
        msg.reply_to_message = SimpleNamespace(message_id=555)
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg

        assert await vote_bot._handle_text_signals(update)
        assert "Couldn't save" in msg.reply_text.call_args[0][0]
        assert 555 in vote_bot._reason_prompts

    @pytest.mark.asyncio
    async def test_confirm_during_vote_write_goes_to_db_after_it(self, vote_bot):
        grace, entered, release = _gate_vote_flow(vote_bot, result=77)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        task = vote_bot._pending_feedback["42"]["task"]
        grace.set(); await entered.wait()
        assert vote_bot._pending_feedback["42"].get("writing")

        ok_update, _ = _query("rsn_ok:42", message_id=555)
        confirm = asyncio.create_task(vote_bot._handle_feedback(ok_update, MagicMock()))
        await asyncio.sleep(0)
        vote_bot.reason_confirm_callback.assert_not_awaited()  # waits for the write
        release.set()
        await confirm; await task

        assert "42" not in vote_bot._pending_reasons
        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "deep dive on preconfs", signal_id=77,
        )
        assert vote_bot.feedback_callback.await_args.kwargs["notes"] is None

    @pytest.mark.asyncio
    async def test_undo_during_vote_write_is_too_late(self, vote_bot):
        grace, entered, release = _gate_vote_flow(vote_bot, result=77)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        task = vote_bot._pending_feedback["42"]["task"]
        grace.set(); await entered.wait()

        undo_update, _ = _query("undo:42")
        await vote_bot._handle_feedback(undo_update, MagicMock())
        assert not task.cancelled()
        release.set()
        await task

    @pytest.mark.asyncio
    async def test_live_reason_targets_the_inserted_row(self, vote_bot):
        grace, _, release = _gate_vote_flow(vote_bot, result=77)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        task = vote_bot._pending_feedback["42"]["task"]
        grace.set(); release.set()
        await task

        ok_update, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(ok_update, MagicMock())
        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "deep dive on preconfs", signal_id=77,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("result", [RuntimeError("insert failed"), None])
    async def test_live_reason_never_falls_back_to_latest_row(self, vote_bot, result):
        # Insert failed, or succeeded without returning a row id
        vote_bot._item_votes["99"] = Vote("up", 1)  # unrelated, keeps the dict non-empty
        grace, _, release = _gate_vote_flow(vote_bot, result=result)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        task = vote_bot._pending_feedback["42"]["task"]
        if result is None:
            grace.set(); release.set(); await task
            ok_update, _ = _query("rsn_ok:42", message_id=555)
            await vote_bot._handle_feedback(ok_update, MagicMock())
            text = vote_bot.application.bot.edit_message_text.call_args[1]["text"]
            assert "not saved" in text
        else:
            grace.set(); release.set(); await task
            # The failed vote took its prompt with it
            assert "42" not in vote_bot._item_prompts
        vote_bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_insert_restores_vote_buttons_and_reports(self, vote_bot):
        grace, _, release = _gate_vote_flow(vote_bot, result=RuntimeError("insert failed"))
        update, q = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        task = vote_bot._pending_feedback["42"]["task"]
        grace.set(); release.set(); await task

        assert "42" not in vote_bot._item_votes
        markup = vote_bot.application.bot.edit_message_reply_markup.call_args[1]["reply_markup"]
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert "vote:42:up:1" in data
        assert "Couldn't save that vote" in vote_bot.application.bot.send_message.call_args[1]["text"]
        vote_bot.application.bot.delete_message.assert_awaited()  # its reason prompt

    @pytest.mark.asyncio
    async def test_reaction_vote_failure_reports(self, vote_bot):
        vote_bot.feedback_callback.side_effect = RuntimeError("insert failed")
        await vote_bot._record_vote("42", Vote("up", 1), 100, source="reaction", grace=False)
        await _settle(vote_bot)
        assert "42" not in vote_bot._item_votes
        vote_bot.reason_callback.assert_not_awaited()
        assert "Couldn't save that vote" in vote_bot.application.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_staged_reason_is_retracted_when_vote_insert_fails(self, vote_bot):
        grace, _, release = _gate_vote_flow(vote_bot, result=RuntimeError("insert failed"))
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        ok_update, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(ok_update, MagicMock())  # staged in the undo window
        assert vote_bot.application.bot.edit_message_text.call_args[1]["text"].startswith("👍 ✅")

        task = vote_bot._pending_feedback["42"]["task"]
        grace.set(); release.set(); await task
        edits = [c[1]["text"] for c in vote_bot.application.bot.edit_message_text.call_args_list]
        assert any("didn't save" in t for t in edits)
        assert vote_bot.feedback_callback.await_args.kwargs["notes"] == "deep dive on preconfs"

    @pytest.mark.asyncio
    async def test_undo_deletes_staged_reason_prompt(self, vote_bot):
        _gate_vote_flow(vote_bot, result=77)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        ok_update, _ = _query("rsn_ok:42", message_id=555)
        await vote_bot._handle_feedback(ok_update, MagicMock())  # staged, shows ✅

        undo_update, _ = _query("undo:42")
        await vote_bot._handle_feedback(undo_update, MagicMock())
        vote_bot.application.bot.delete_message.assert_awaited_with(chat_id="12345", message_id=555)
        assert "42" not in vote_bot._staged_prompts and "42" not in vote_bot._pending_reasons

    @pytest.mark.asyncio
    async def test_typed_reason_in_undo_window_is_acknowledged_as_pending(self, vote_bot):
        _gate_vote_flow(vote_bot, result=77)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        msg = MagicMock()
        msg.text = "mine"
        msg.reply_to_message = SimpleNamespace(message_id=555)
        msg.reply_text = AsyncMock()
        u = MagicMock(); u.message = msg
        assert await vote_bot._handle_text_signals(u)
        assert "undo window" in msg.reply_text.call_args[0][0]
        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_prompt_discarded_in_flight_is_closed(self, vote_bot):
        sent = asyncio.Event()
        async def send(**kw):
            # Vote undone while the prompt is being sent
            vote_bot._item_votes.pop("42", None)
            return SimpleNamespace(message_id=556)
        vote_bot.application.bot.send_message = AsyncMock(side_effect=send)
        vote_bot._item_votes["42"] = Vote("up", 1)
        await vote_bot._propose_reason("42", Vote("up", 1), 100)
        assert 556 in vote_bot._closed_prompts

        ok_update, q = _query("rsn_ok:42", message_id=556)
        q.message.text = "👍 Liked because: deep dive on preconfs?"
        q.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(ok_update, MagicMock())
        vote_bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_queued_ok_after_skip_does_not_reopen(self, vote_bot):
        open_text = "👍 Liked because: guess?"
        skip_update, q1 = _query("rsn_skip:42", message_id=555)
        q1.message.text = open_text
        q1.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(skip_update, MagicMock())

        # A ✅ queued before the skip landed still carries the open text
        ok_update, q2 = _query("rsn_ok:42", message_id=555)
        q2.message.text = open_text
        q2.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(ok_update, MagicMock())

        vote_bot.reason_confirm_callback.assert_not_awaited()
        q2.edit_message_text.assert_not_awaited()
        assert "42" not in vote_bot._item_prompts

    @pytest.mark.asyncio
    async def test_late_undo_removes_the_button(self, vote_bot):
        grace, entered, release = _gate_vote_flow(vote_bot, result=77)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        task = vote_bot._pending_feedback["42"]["task"]
        grace.set(); await entered.wait()

        undo_update, q = _query("undo:42")
        await vote_bot._handle_feedback(undo_update, MagicMock())
        rows = q.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert not any(b.callback_data.startswith("undo:") for row in rows for b in row)
        release.set()
        await task

    @pytest.mark.asyncio
    async def test_await_vote_write_propagates_our_cancellation(self, vote_bot):
        from src.bot.feedback import FeedbackMixin
        child = asyncio.create_task(asyncio.sleep(10))
        waiter = asyncio.create_task(FeedbackMixin._await_vote_write(child))
        await asyncio.sleep(0)
        child.cancel()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    @pytest.mark.asyncio
    async def test_reason_edit_then_typed_reply(self, vote_bot):
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"

        edit_update, query = _query("rsn_edit:42", message_id=555)
        await vote_bot._handle_feedback(edit_update, MagicMock())

        msg = MagicMock()
        msg.text = "because it quantifies L1 inclusion delay"
        msg.chat_id = 12345
        msg.reply_to_message = SimpleNamespace(message_id=555)
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg

        consumed = await vote_bot._handle_text_signals(update)

        assert consumed
        assert vote_bot.reason_confirm_callback.await_args.args == (
            "42", "because it quantifies L1 inclusion delay"
        )

    @pytest.mark.asyncio
    async def test_message_after_edit_without_reply_is_not_a_reason(self, vote_bot):
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        edit_update, _ = _query("rsn_edit:42", message_id=555)
        await vote_bot._handle_feedback(edit_update, MagicMock())

        msg = MagicMock()
        msg.text = "https://x.com/nikitabier/status/2116246313914479047"
        msg.chat_id = 12345
        msg.reply_to_message = None
        update = MagicMock(); update.message = msg

        assert not await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()
        assert 555 in vote_bot._reason_prompts  # still answerable by reply

    @pytest.mark.asyncio
    async def test_reply_to_item_saves_note(self, vote_bot):
        vote_bot._message_items[100] = "42"
        msg = MagicMock()
        msg.text = "revisit when the spec lands"
        msg.chat_id = 12345
        msg.reply_to_message = SimpleNamespace(message_id=100)
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg

        assert await vote_bot._handle_text_signals(update)
        vote_bot.note_callback.assert_awaited_once_with("42", "revisit when the spec lands", 100)

    @pytest.mark.asyncio
    async def test_plain_text_not_consumed(self, vote_bot):
        msg = MagicMock()
        msg.text = "@someone"
        msg.chat_id = 12345
        msg.reply_to_message = None
        update = MagicMock(); update.message = msg
        assert not await vote_bot._handle_text_signals(update)


class TestSkipVote:
    @pytest.mark.asyncio
    async def test_skip_button_saves_vote_without_reason_prompt(self, vote_bot):
        update, query = _query("vote:42:skip:1", message_id=100)
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)

        # Undo grace like any button vote, 😐 label, and no reason proposal
        row = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard[0]
        assert row[0].text == "😐" and row[1].callback_data == "undo:42"
        assert vote_bot._item_votes["42"] == Vote("skip", 1)
        vote_bot.reason_callback.assert_not_awaited()
        vote_bot.application.bot.send_message.assert_not_awaited()
        vote_bot._pending_feedback["42"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_skip_reaction(self, vote_bot):
        vote_bot._message_items[100] = "42"
        mr = SimpleNamespace(
            chat=SimpleNamespace(id=12345), message_id=100,
            new_reaction=[SimpleNamespace(emoji="😐")], old_reaction=[],
        )
        update = MagicMock(); update.message_reaction = mr
        await vote_bot._handle_reaction(update, MagicMock())
        await _settle(vote_bot)
        kwargs = vote_bot.feedback_callback.call_args[1]
        assert (kwargs["vote"], kwargs["source"]) == ("skip", "reaction")
        vote_bot.reason_callback.assert_not_awaited()


class TestMeh:
    @pytest.mark.asyncio
    async def test_footer_carries_window_in_callback(self, vote_bot):
        from datetime import datetime, timezone
        vote_bot.meh_callback = AsyncMock(return_value=2)
        since = datetime(2026, 11, 22, 1, 0, tzinfo=timezone.utc)
        until = datetime(2026, 11, 22, 1, 10, tzinfo=timezone.utc)

        await vote_bot.send_digest_footer(since, until)

        markup = vote_bot.application.bot.send_message.call_args[1]["reply_markup"]
        assert markup.inline_keyboard[0][0].callback_data == f"meh:{int(since.timestamp())}:{int(until.timestamp())}"

    @pytest.mark.asyncio
    async def test_footer_skipped_without_callback(self, vote_bot):
        from datetime import datetime, timezone
        vote_bot.meh_callback = None
        await vote_bot.send_digest_footer(datetime.now(timezone.utc), datetime.now(timezone.utc))
        vote_bot.application.bot.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_press_marks_rest_and_reports_count(self, vote_bot):
        from datetime import datetime, timezone
        vote_bot.meh_callback = AsyncMock(return_value=4)
        update, query = _query("meh:1763773200:1763773800", message_id=900)

        await vote_bot._handle_feedback(update, MagicMock())

        since, until = vote_bot.meh_callback.call_args[0]
        assert since == datetime.fromtimestamp(1763773200, tz=timezone.utc)
        assert until == datetime.fromtimestamp(1763773800, tz=timezone.utc)
        assert "4 unvoted items" in query.edit_message_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_press_with_nothing_left(self, vote_bot):
        vote_bot.meh_callback = AsyncMock(return_value=0)
        update, query = _query("meh:1763773200:1763773800", message_id=900)
        await vote_bot._handle_feedback(update, MagicMock())
        assert "Nothing left" in query.edit_message_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_bad_callback_is_ignored(self, vote_bot):
        vote_bot.meh_callback = AsyncMock()
        update, query = _query("meh:oops", message_id=900)
        await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.meh_callback.assert_not_awaited()


class TestVoteOnTwoCards:
    @pytest.mark.asyncio
    async def test_second_card_takes_the_undo_from_the_first(self, vote_bot):
        first, _ = _query("vote:42:up:1", message_id=100)
        await vote_bot._handle_feedback(first, MagicMock())
        second, _ = _query("vote:42:down:1", message_id=200)
        await vote_bot._handle_feedback(second, MagicMock())
        edit = vote_bot.application.bot.edit_message_reply_markup.call_args[1]
        assert edit["message_id"] == 100
        assert edit["reply_markup"].inline_keyboard[0][0].callback_data == "vote:42:up:2"

        # A tap that was already on its way must not touch the second card's vote
        stale, query = _query("undo:42", message_id=100)
        await vote_bot._handle_feedback(stale, MagicMock())
        assert vote_bot._pending_feedback["42"]["message_id"] == 200
        assert vote_bot._item_votes["42"] == Vote("down", 1)
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[0][0].callback_data == "vote:42:up:2"

        undo, _ = _query("undo:42", message_id=200)
        await vote_bot._handle_feedback(undo, MagicMock())
        assert "42" not in vote_bot._pending_feedback
        await _settle(vote_bot)


class TestReactions:
    def _reaction_update(self, message_id, new, old, chat_id=12345):
        mr = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            message_id=message_id,
            new_reaction=[SimpleNamespace(emoji=e) for e in new],
            old_reaction=[SimpleNamespace(emoji=e) for e in old],
        )
        update = MagicMock(); update.message_reaction = mr
        return update

    @pytest.mark.asyncio
    async def test_reaction_votes_immediately(self, vote_bot):
        vote_bot._message_items[100] = "42"

        await vote_bot._handle_reaction(self._reaction_update(100, ["🔥"], []), MagicMock())
        await _settle(vote_bot)

        vote_bot.feedback_callback.assert_awaited_once()
        kwargs = vote_bot.feedback_callback.call_args[1]
        assert (kwargs["vote"], kwargs["strength"], kwargs["source"]) == ("up", 2, "reaction")
        assert "42" not in vote_bot._pending_feedback
        vote_bot.reason_callback.assert_awaited_once_with("42", "up", 2)

    @pytest.mark.asyncio
    async def test_reaction_removal_retracts(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot._item_votes["42"] = Vote("up", 1)
        vote_bot._vote_origins["42"] = ("reaction", 100)

        await vote_bot._handle_reaction(self._reaction_update(100, [], ["👍"]), MagicMock())

        vote_bot.retract_vote_callback.assert_awaited_once_with("42", 100)
        assert "42" not in vote_bot._item_votes
        vote_bot.feedback_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reaction_change_replaces_vote(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot._item_votes["42"] = Vote("up", 1)

        await vote_bot._handle_reaction(self._reaction_update(100, ["👎"], ["👍"]), MagicMock())

        vote_bot.retract_vote_callback.assert_not_awaited()
        assert vote_bot.feedback_callback.call_args[1]["replace"] is True  # old row goes once this is saved
        assert vote_bot.feedback_callback.call_args[1]["vote"] == "down"

    @pytest.mark.asyncio
    async def test_change_after_restart_uses_old_reaction(self, vote_bot):
        """Persisted 👍, bot restarted (no in-memory vote), user switches to 👎."""
        vote_bot._message_items[100] = "42"
        assert "42" not in vote_bot._item_votes

        await vote_bot._handle_reaction(self._reaction_update(100, ["👎"], ["👍"]), MagicMock())

        vote_bot.retract_vote_callback.assert_not_awaited()
        assert vote_bot.feedback_callback.call_args[1]["replace"] is True  # old row goes once this is saved
        assert vote_bot.feedback_callback.call_args[1]["vote"] == "down"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pending", [True, False])
    async def test_removing_matching_reaction_keeps_button_vote(self, vote_bot, pending):
        """👍 button, same 👍 reaction (no new vote), reaction removed."""
        vote_bot.retract_vote_callback.return_value = {"removed": 0, "latest": None}
        grace, _, release = _gate_vote_flow(vote_bot, 7)
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        if not pending:
            task = vote_bot._pending_feedback["42"]["task"]
            grace.set(); release.set()
            await task
        await vote_bot._handle_reaction(self._reaction_update(100, ["👍"], []), MagicMock())
        await vote_bot._handle_reaction(self._reaction_update(100, [], ["👍"]), MagicMock())
        assert vote_bot._item_votes["42"] == Vote("up", 1)
        assert ("42" in vote_bot._pending_feedback) is pending
        grace.set(); release.set()
        await _settle(vote_bot)

    @pytest.mark.asyncio
    async def test_unrelated_emoji_next_to_a_vote_changes_nothing(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot._item_votes["42"] = Vote("down", 1)  # cast on another message since
        await vote_bot._handle_reaction(self._reaction_update(100, ["👍", "🤡"], ["👍"]), MagicMock())
        vote_bot.feedback_callback.assert_not_awaited()
        vote_bot.retract_vote_callback.assert_not_awaited()
        assert vote_bot._item_votes["42"] == Vote("down", 1)

    @pytest.mark.asyncio
    async def test_failed_change_goes_back_to_the_saved_vote(self, vote_bot):
        vote_bot._message_items[100] = "42"
        await vote_bot._handle_reaction(self._reaction_update(100, ["👍"], []), MagicMock())
        await _settle(vote_bot)
        vote_bot.feedback_callback.side_effect = RuntimeError("db down")
        await vote_bot._handle_reaction(self._reaction_update(100, ["👎"], ["👍"]), MagicMock())
        assert vote_bot._item_votes["42"] == Vote("up", 1)
        keyboard = vote_bot.application.bot.edit_message_reply_markup.call_args[1]["reply_markup"]
        assert keyboard.inline_keyboard[0][0].text == "👍"
        assert "What counts now: 👍" in vote_bot.application.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_failed_change_after_restart_trusts_the_database(self, vote_bot):
        """old_reaction shows 👍, but no vote of it was ever saved."""
        vote_bot._message_items[100] = "42"
        vote_bot.latest_vote_callback = AsyncMock(return_value=None)
        vote_bot.feedback_callback.side_effect = RuntimeError("db down")
        await vote_bot._handle_reaction(self._reaction_update(100, ["👎"], ["👍"]), MagicMock())
        assert "42" not in vote_bot._item_votes
        assert "What counts now" not in vote_bot.application.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_failed_reaction_over_pending_button_shows_older_saved_vote(self, vote_bot):
        vote_bot._message_items[200] = "42"
        vote_bot.latest_vote_callback = AsyncMock(return_value={
            "id": 1, "value": "up", "strength": 2, "source": "button", "telegram_message_id": 90,
        })
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.feedback_callback.side_effect = RuntimeError("db down")
        await vote_bot._handle_reaction(self._reaction_update(200, ["👎"], []), MagicMock())
        await _settle(vote_bot)
        assert vote_bot._item_votes["42"] == Vote("up", 2)
        assert vote_bot._vote_origins["42"] == ("button", 90)
        assert "What counts now: 🔥" in vote_bot.application.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_first_reaction_replaces_nothing(self, vote_bot):
        """A pending button vote is cancelled, but no saved row is the reaction's to delete."""
        vote_bot._message_items[200] = "42"
        update, _ = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        await vote_bot._handle_reaction(self._reaction_update(200, ["👎"], []), MagicMock())
        await _settle(vote_bot)
        assert "replace" not in vote_bot.feedback_callback.call_args[1]

    @pytest.mark.asyncio
    async def test_changed_reaction_is_saved_even_if_it_matches_the_current_vote(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot._item_votes["42"] = Vote("down", 1)  # cast on another card
        await vote_bot._handle_reaction(self._reaction_update(100, ["👎"], ["👍"]), MagicMock())
        assert vote_bot.feedback_callback.call_args[1]["replace"] is True

    @pytest.mark.asyncio
    async def test_failed_retraction_keeps_vote_and_reports(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot._item_votes["42"] = Vote("up", 1)
        vote_bot._vote_origins["42"] = ("reaction", 100)
        vote_bot.retract_vote_callback.side_effect = RuntimeError("db down")
        await vote_bot._handle_reaction(self._reaction_update(100, [], ["👍"]), MagicMock())
        assert vote_bot._item_votes["42"] == Vote("up", 1)
        vote_bot.application.bot.edit_message_reply_markup.assert_not_awaited()
        assert "Couldn't confirm" in vote_bot.application.bot.send_message.call_args[1]["text"]
        # Retrying works even if the first delete had gone through after all
        vote_bot.retract_vote_callback.side_effect = None
        vote_bot.retract_vote_callback.return_value = {"removed": 0, "latest": None}
        await vote_bot._handle_reaction(self._reaction_update(100, ["👍"], []), MagicMock())
        await vote_bot._handle_reaction(self._reaction_update(100, [], ["👍"]), MagicMock())
        assert "42" not in vote_bot._item_votes

    @pytest.mark.asyncio
    async def test_retraction_shows_the_vote_that_counts_now(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot.retract_vote_callback.return_value = {"removed": 1, "latest": {
            "id": 3, "value": "up", "strength": 2, "source": "button", "telegram_message_id": 90,
        }}
        await vote_bot._handle_reaction(self._reaction_update(100, [], ["👎"]), MagicMock())
        assert vote_bot._item_votes["42"] == Vote("up", 2)
        keyboard = vote_bot.application.bot.edit_message_reply_markup.call_args[1]["reply_markup"]
        assert keyboard.inline_keyboard[0][0].text == "🔥"

    @pytest.mark.asyncio
    async def test_unknown_message_falls_back_to_lookup(self, vote_bot):
        vote_bot.lookup_message_callback = AsyncMock(
            return_value={"item_id": "77", "author_username": "bob"}
        )
        await vote_bot._handle_reaction(self._reaction_update(900, ["👍"], []), MagicMock())
        vote_bot.lookup_message_callback.assert_awaited_once_with(900)
        assert vote_bot.feedback_callback.call_args[1]["item_id"] == "77"

    @pytest.mark.asyncio
    async def test_other_chat_ignored(self, vote_bot):
        vote_bot._message_items[100] = "42"
        await vote_bot._handle_reaction(
            self._reaction_update(100, ["👍"], [], chat_id=999), MagicMock()
        )
        vote_bot.feedback_callback.assert_not_awaited()


class TestSendItemRouting:
    @pytest.mark.asyncio
    async def test_tweet_without_content_type_uses_tweet_layout(self, vote_bot, sample_tweet):
        tweet = {k: v for k, v in sample_tweet.items() if k != "content_type"}
        tweet["article"] = None
        msg_id = await vote_bot._send_item(tweet, position=(1, 1))
        assert msg_id == 555
        text = vote_bot.application.bot.send_message.call_args[1]["text"]
        assert "View Tweet" in text

    def test_article_formatter_tolerates_missing_article(self, vote_bot):
        post = {"item_id": "blog_1", "author_username": "x.io", "author_name": "X", "text": "Body", "url": "https://x.io/p",
                "article": None, "content_type": "blog_post"}
        assert "Body" in vote_bot._format_blog_scored_message(post)
        assert "Body" in vote_bot._format_blog_like_message(post)


class TestPlainMessages:
    def _update(self, text, forward=None):
        msg = MagicMock()
        msg.text = text
        msg.chat_id = 12345
        msg.reply_to_message = None
        msg.forward_origin = forward
        status = MagicMock(); status.edit_text = AsyncMock()
        msg.reply_text = AsyncMock(return_value=status)
        update = MagicMock(); update.message = msg
        return update

    @pytest.mark.asyncio
    async def test_url_with_words_is_liked_with_reason(self, vote_bot):
        vote_bot.capture_url_callback = AsyncMock(return_value={
            "item_id": "blog_1", "author_username": "example.com", "text": "Post", "url": "https://example.com/p",
            "content_type": "blog_post",
        })
        update = self._update("great read https://example.com/p the preconf section")
        await vote_bot._handle_default_message(update, MagicMock())
        await _settle(vote_bot)

        vote_bot.capture_url_callback.assert_awaited_once_with("https://example.com/p")
        assert vote_bot._pending_reasons["blog_1"] == "great read the preconf section"
        vote_bot.reason_callback.assert_not_awaited()
        vote_bot._pending_feedback["blog_1"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_dislike_verb_records_downvote(self, vote_bot):
        vote_bot.capture_url_callback = AsyncMock(return_value={
            "item_id": "blog_2", "author_username": "example.com", "text": "Post", "url": "https://example.com/q",
            "content_type": "blog_post",
        })
        await vote_bot._handle_default_message(self._update(":dislike https://example.com/q shallow"), MagicMock())
        await _settle(vote_bot)
        assert vote_bot._item_votes["blog_2"] == Vote("down", 1)
        assert vote_bot._pending_reasons["blog_2"] == "shallow"
        vote_bot._pending_feedback["blog_2"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_star_verb(self, vote_bot):
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        update = self._update(":star @dankrad")
        await vote_bot._handle_default_message(update, MagicMock())
        vote_bot.favorite_author_callback.assert_awaited_once_with(username="dankrad")

    @pytest.mark.asyncio
    async def test_plain_text_gets_usage_not_capture(self, vote_bot):
        vote_bot.capture_text_callback = AsyncMock()
        update = self._update("Based rollups only make sense if L1 inclusion is cheap and fast.")
        await vote_bot._handle_default_message(update, MagicMock())
        vote_bot.capture_text_callback.assert_not_awaited()
        assert ":note" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_note_verb_captures_text(self, vote_bot):
        vote_bot.capture_text_callback = AsyncMock(return_value={
            "item_id": "note_1", "author_username": "me", "text": "A thought", "content_type": "note",
        })
        await vote_bot._handle_default_message(self._update(":note A thought"), MagicMock())
        await _settle(vote_bot)
        vote_bot.capture_text_callback.assert_awaited_once_with("A thought", None)
        vote_bot._pending_feedback["note_1"]["task"].cancel()


class TestTrackingLinks:
    def test_direct_link_without_redirect_base(self, bot):
        assert bot._link({"item_id": "42", "url": "https://x.com/a/status/42"}) == "https://x.com/a/status/42"

    def test_redirect_link_when_configured(self):
        tracked = TelegramCurator(
            bot_token="fake:token", chat_id="1", redirect_base_url="https://app.example"
        )
        assert tracked._link({"item_id": "42", "url": "https://x.com/a/status/42"}) == "https://app.example/r/42"


# --- _format_thread_message ---

class TestFormatThreadMessage:
    def _make_thread_tweets(self, n):
        """Generate n tweet dicts for a thread."""
        return [
            {
                "item_id": str(i),
                "author_username": "alice",
                "author_name": "Alice",
                "text": f"Tweet number {i}",
                "created_at": f"2025-01-15T10:{i:02d}:00+00:00",
                "is_retweet": False,
                "quoted_tweet": None,
                "metrics": {"likes": 0, "retweets": 0, "replies": 0, "views": 0},
                "url": f"https://twitter.com/alice/status/{i}",
                "raw_data": {},
            }
            for i in range(1, n + 1)
        ]

    def test_header_shows_author_and_count(self, bot):
        tweets = self._make_thread_tweets(3)
        msg = bot._format_thread_message(tweets)

        assert "Thread by @alice (3 tweets)" in msg

    def test_tweets_numbered(self, bot):
        tweets = self._make_thread_tweets(3)
        msg = bot._format_thread_message(tweets)

        assert "[1/3]" in msg
        assert "[2/3]" in msg
        assert "[3/3]" in msg

    def test_tweet_text_included(self, bot):
        tweets = self._make_thread_tweets(2)
        msg = bot._format_thread_message(tweets)

        assert "Tweet number 1" in msg
        assert "Tweet number 2" in msg

    def test_footer_link_to_last_tweet(self, bot):
        tweets = self._make_thread_tweets(3)
        msg = bot._format_thread_message(tweets)

        assert "https://twitter.com/alice/status/3" in msg
        assert "View on Twitter" in msg

    def test_html_escaping(self, bot):
        tweets = self._make_thread_tweets(1)
        tweets[0]["text"] = "x < y & y > z"
        msg = bot._format_thread_message(tweets)

        assert "x &lt; y &amp; y &gt; z" in msg

    def test_single_tweet_thread(self, bot):
        tweets = self._make_thread_tweets(1)
        msg = bot._format_thread_message(tweets)

        assert "1 tweets" in msg
        assert "[1/1]" in msg


class TestQuotedTweetVote:
    @pytest.mark.asyncio
    async def test_quote_tweet_gets_quoted_row(self, vote_bot, sample_quote_tweet, sample_tweet):
        await vote_bot.send_tweet(sample_quote_tweet)
        rows = vote_bot.application.bot.send_message.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].callback_data == "qt:888999000"
        assert vote_bot._quoted_items["555666777"] == "888999000"

        await vote_bot.send_tweet(sample_tweet)
        rows = vote_bot.application.bot.send_message.call_args[1]["reply_markup"].inline_keyboard
        assert all(not b.callback_data.startswith("qt:") for row in rows for b in row)

    @pytest.mark.asyncio
    async def test_qt_button_posts_quoted_tweet_with_vote_keyboard(self, vote_bot, sample_tweet):
        quoted = dict(sample_tweet, item_id="888999000", author_username="vitalikbuterin",
                      url="https://twitter.com/vitalikbuterin/status/888999000")
        vote_bot.like_tweet_callback = AsyncMock(return_value=quoted)
        vote_bot.mark_sent_callback = AsyncMock()
        update, query = _query("qt:888999000")

        await vote_bot._handle_feedback(update, MagicMock())

        vote_bot.like_tweet_callback.assert_awaited_once_with("888999000")
        kwargs = vote_bot.application.bot.send_message.call_args[1]
        assert "@vitalikbuterin" in kwargs["text"]
        rows = kwargs["reply_markup"].inline_keyboard
        assert [b.callback_data for b in rows[0]] == [
            "vote:888999000:up:2", "vote:888999000:up:1", "vote:888999000:down:1",
            "vote:888999000:skip:1",
        ]
        assert rows[1][0].callback_data == "fav:vitalikbuterin:888999000"
        # No vote is recorded until the user taps one on the new message
        vote_bot.feedback_callback.assert_not_awaited()
        assert vote_bot._message_items[555] == "888999000"
        vote_bot.mark_sent_callback.assert_awaited_once_with("888999000", 555)
        query.edit_message_reply_markup.assert_not_awaited()  # original keyboard untouched

    @pytest.mark.asyncio
    async def test_qt_button_tweet_not_found(self, vote_bot):
        vote_bot.like_tweet_callback = AsyncMock(return_value=None)
        update, query = _query("qt:1")
        await vote_bot._handle_feedback(update, MagicMock())
        assert "not found" in vote_bot.application.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_undo_keeps_quoted_row(self, vote_bot):
        vote_bot._quoted_items["42"] = "888"
        update, query = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        update, query = _query("undo:42")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].callback_data == "qt:888"

    @pytest.mark.asyncio
    async def test_fav_rerender_recovers_quoted_row_from_db_after_restart(self, vote_bot):
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        vote_bot.lookup_message_callback = AsyncMock(return_value={
            "item_id": "42", "raw_data": {"referenced_tweets": [{"type": "quoted", "id": "777"}]},
        })
        update, query = _query("fav:alice:42")
        await vote_bot._handle_feedback(update, MagicMock())
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].callback_data == "qt:777"


class TestQuotedRowPersistence:
    @pytest.mark.asyncio
    async def test_reaction_removal_keeps_quoted_row(self, vote_bot):
        vote_bot._quoted_items["42"] = "888"
        vote_bot._message_items[100] = "42"
        update = MagicMock()
        update.message_reaction = SimpleNamespace(
            chat=SimpleNamespace(id=12345), message_id=100,
            new_reaction=[], old_reaction=[SimpleNamespace(emoji="👍")],
        )
        await vote_bot._handle_reaction(update, MagicMock())
        kwargs = vote_bot.application.bot.edit_message_reply_markup.call_args[1]
        assert kwargs["reply_markup"].inline_keyboard[-1][0].callback_data == "qt:888"

    @pytest.mark.asyncio
    async def test_reaction_removal_recovers_quoted_row_from_db(self, vote_bot):
        vote_bot._message_items[100] = "42"
        vote_bot.lookup_message_callback = AsyncMock(return_value={
            "item_id": "42", "raw_data": {"referenced_tweets": [{"type": "quoted", "id": "777"}]},
        })
        update = MagicMock()
        update.message_reaction = SimpleNamespace(
            chat=SimpleNamespace(id=12345), message_id=100,
            new_reaction=[], old_reaction=[SimpleNamespace(emoji="👍")],
        )
        await vote_bot._handle_reaction(update, MagicMock())
        kwargs = vote_bot.application.bot.edit_message_reply_markup.call_args[1]
        assert kwargs["reply_markup"].inline_keyboard[-1][0].callback_data == "qt:777"


class TestAlreadySent:
    """Tapping the quoted / parent button for a tweet that is in the chat."""

    def _bot(self, vote_bot, sample_tweet, **row):
        vote_bot.like_tweet_callback = AsyncMock(return_value=dict(sample_tweet, item_id="9", **row))
        vote_bot.mark_sent_callback = AsyncMock()
        return vote_bot.application.bot.send_message

    async def _tap(self, vote_bot):
        update, _ = _query("qt:9")
        await vote_bot._handle_feedback(update, MagicMock())

    @pytest.mark.asyncio
    async def test_replies_to_stored_message_instead_of_copying(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=12345)
        await self._tap(vote_bot)
        send.assert_awaited_once()
        kwargs = send.call_args[1]
        assert kwargs["reply_to_message_id"] == 321
        assert "Already here" in kwargs["text"] and "reply_markup" not in kwargs
        vote_bot.mark_sent_callback.assert_not_awaited()  # the original stays the item's message

    @pytest.mark.asyncio
    async def test_memory_serves_when_row_has_no_message_yet(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet)
        vote_bot._message_items[77] = "9"
        await self._tap(vote_bot)
        assert send.call_args[1]["reply_to_message_id"] == 77

    @pytest.mark.asyncio
    async def test_known_original_needs_no_lookup(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet)
        vote_bot._message_items[77] = "9"
        vote_bot.like_tweet_callback.side_effect = RuntimeError("db down")
        await self._tap(vote_bot)
        assert send.call_args[1]["reply_to_message_id"] == 77

    @pytest.mark.asyncio
    async def test_second_tap_points_at_original_not_at_pointer(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=12345)
        await self._tap(vote_bot)
        assert vote_bot._message_items[555] == "9"  # a note on the pointer reaches the tweet
        await self._tap(vote_bot)
        assert [c[1]["reply_to_message_id"] for c in send.call_args_list] == [321, 321]

    @pytest.mark.asyncio
    async def test_deleted_message_gets_a_new_copy_that_becomes_the_original(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=12345)

        async def reply_fails(**kw):
            if kw.get("reply_to_message_id") == 321:
                raise telegram.error.BadRequest("Message to be replied not found")
            return SimpleNamespace(message_id=600)
        send.side_effect = reply_fails
        await self._tap(vote_bot)
        assert send.call_args[1]["reply_markup"].inline_keyboard[0][0].callback_data == "vote:9:up:2"
        vote_bot.mark_sent_callback.assert_awaited_once_with("9", 600, replacement=True)
        await self._tap(vote_bot)
        assert send.call_args[1]["reply_to_message_id"] == 600

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        telegram.error.TimedOut(), telegram.error.BadRequest("Chat not found"),
    ])
    async def test_other_errors_send_no_copy_and_keep_mapping(self, vote_bot, sample_tweet, error):
        send = self._bot(vote_bot, sample_tweet)
        vote_bot._message_items[77] = "9"
        send.side_effect = error
        await self._tap(vote_bot)
        send.assert_awaited_once()
        assert vote_bot._message_items[77] == "9"

    @pytest.mark.asyncio
    async def test_replacement_copy_keeps_delivery_time(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=12345,
                         sent_to_telegram="2026-12-13T08:00:00Z")
        send.side_effect = [
            telegram.error.BadRequest("Message to be replied not found"),
            SimpleNamespace(message_id=600),
        ]
        await self._tap(vote_bot)
        vote_bot.mark_sent_callback.assert_awaited_once_with("9", 600, replacement=True)

    async def _react(self, vote_bot, message_id, new, old):
        update = MagicMock()
        update.message_reaction = SimpleNamespace(
            chat=SimpleNamespace(id=12345), message_id=message_id,
            new_reaction=[SimpleNamespace(emoji=e) for e in new],
            old_reaction=[SimpleNamespace(emoji=e) for e in old],
        )
        await vote_bot._handle_reaction(update, MagicMock())
        await _settle(vote_bot)

    @pytest.mark.asyncio
    async def test_reaction_on_pointer_updates_the_original(self, vote_bot, sample_tweet):
        self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=12345)
        await self._tap(vote_bot)
        edit = vote_bot.application.bot.edit_message_reply_markup
        await self._react(vote_bot, 555, ["👍"], [])
        assert edit.call_args[1]["message_id"] == 321
        assert edit.call_args[1]["reply_markup"].inline_keyboard[0][0].callback_data == "voted"
        await self._react(vote_bot, 555, [], ["👍"])
        vote_bot.retract_vote_callback.assert_awaited_once_with("9", 555)
        assert edit.call_args[1]["message_id"] == 321
        assert edit.call_args[1]["reply_markup"].inline_keyboard[0][0].callback_data == "vote:9:up:2"

    @pytest.mark.asyncio
    async def test_removing_pointer_reaction_keeps_newer_vote_on_original(self, vote_bot, sample_tweet):
        self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=12345)
        await self._tap(vote_bot)
        await self._react(vote_bot, 555, ["👍"], [])
        update, _ = _query("vote:9:up:2", message_id=321)
        await vote_bot._handle_feedback(update, MagicMock())
        await self._react(vote_bot, 555, [], ["👍"])
        # Its own row goes (an Undo must not bring it back); the button vote stays
        vote_bot.retract_vote_callback.assert_awaited_once_with("9", 555)
        assert vote_bot._item_votes["9"] == Vote("up", 2)
        assert "9" in vote_bot._pending_feedback  # still inside its undo window

    @pytest.mark.asyncio
    async def test_removal_after_restart_that_matches_no_row_changes_nothing(self, vote_bot):
        vote_bot._message_items[321] = "9"
        vote_bot.retract_vote_callback = AsyncMock(return_value={
            "removed": 0, "latest": {"id": 5, "value": "up", "strength": 1},
        })
        await self._react(vote_bot, 321, [], ["👍"])
        vote_bot.application.bot.edit_message_reply_markup.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chat", [999, None])
    async def test_message_of_another_chat_is_not_pointed_at(self, vote_bot, sample_tweet, chat):
        send = self._bot(vote_bot, sample_tweet, telegram_message_id=321, telegram_chat_id=chat)
        await self._tap(vote_bot)
        send.assert_awaited_once()
        assert "reply_to_message_id" not in send.call_args[1]
        vote_bot.mark_sent_callback.assert_awaited_once_with("9", 555, replacement=True)

    @pytest.mark.asyncio
    async def test_sent_by_digest_during_lookup(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet)

        async def lookup(item_id):
            vote_bot._message_items[77] = "9"  # the digest delivers it meanwhile
            return dict(sample_tweet, item_id="9")
        vote_bot.like_tweet_callback = AsyncMock(side_effect=lookup)
        await self._tap(vote_bot)
        send.assert_awaited_once()
        assert send.call_args[1]["reply_to_message_id"] == 77

    @pytest.mark.asyncio
    async def test_note_on_pointer_from_before_restart_is_not_captured(self, vote_bot):
        from src.feedback_flow import ALREADY_HERE
        vote_bot.like_tweet_callback = AsyncMock()
        message = MagicMock(text="see https://x.com/a/status/1 too")
        message.reply_text = AsyncMock()
        message.reply_to_message = SimpleNamespace(message_id=555, text=ALREADY_HERE, reply_markup=None)
        assert await vote_bot._handle_text_signals(MagicMock(message=message)) is True
        assert "Reply to the tweet itself" in message.reply_text.call_args[0][0]
        vote_bot.like_tweet_callback.assert_not_awaited()
        vote_bot.note_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tweet_still_to_come_in_running_digest(self, vote_bot, sample_tweet):
        send = self._bot(vote_bot, sample_tweet)
        other, own = DigestRun({"9": 3}), DigestRun({"9": 14})
        own.messages.add(100)  # the tapped message
        vote_bot._digest_runs = [other, own]
        await self._tap(vote_bot)
        vote_bot.like_tweet_callback.assert_not_awaited()
        assert "#14" in send.call_args[1]["text"]
        vote_bot._digest_runs = [other]  # tapped from outside that digest: its number means nothing
        await self._tap(vote_bot)
        assert "coming up" in send.call_args[1]["text"] and "#" not in send.call_args[1]["text"]


class TestDigestPositionLabels:
    @staticmethod
    def _tweet(sample_tweet, item_id, quotes=None, replies_to=None):
        refs = [{"type": "quoted", "id": quotes}] if quotes else []
        refs += [{"type": "replied_to", "id": replies_to}] if replies_to else []
        return dict(sample_tweet, item_id=item_id, raw_data={"referenced_tweets": refs})

    @staticmethod
    async def _labels(vote_bot, groups, fail=()):
        """{item_id: [texts of its qt: buttons]} for a digest of ``groups``."""
        seen, n = {}, iter(range(1000, 2000))

        async def send(**kw):
            markup = kw.get("reply_markup")
            if markup:
                item_id = markup.inline_keyboard[0][0].callback_data.split(":")[1]
                if item_id in fail:
                    raise RuntimeError("rejected")
                seen[item_id] = [b.text for r in markup.inline_keyboard for b in r
                                 if b.callback_data.startswith("qt:")]
            return SimpleNamespace(message_id=next(n))
        vote_bot.application.bot.send_message = AsyncMock(side_effect=send)
        await vote_bot.send_daily_digest(groups, delay_seconds=0)
        return seen

    @pytest.mark.asyncio
    async def test_below_above_and_absent(self, vote_bot, sample_tweet):
        t = lambda *a, **k: self._tweet(sample_tweet, *a, **k)
        seen = await self._labels(vote_bot, [
            [t("1", quotes="3")], [t("2", quotes="404")], [t("3"), t("4", replies_to="3")],
        ])
        assert seen == {
            "1": ["💬 Quoted tweet is #3 below"],
            "2": ["💬 Vote quoted tweet"],
            "3": [],
            "4": ["↩️ Parent tweet is #3 above"],
        }
        assert vote_bot._digest_runs == []

    @pytest.mark.asyncio
    async def test_quote_and_parent_of_the_same_tweet_keep_their_own_labels(self, vote_bot, sample_tweet):
        from src.feedback_flow import vote_buttons
        seen = await self._labels(vote_bot, [
            [self._tweet(sample_tweet, "1")], [self._tweet(sample_tweet, "2", quotes="1", replies_to="1")],
        ])
        texts = ["💬 Quoted tweet is #1 above", "↩️ Parent tweet is #1 above"]
        assert seen["2"] == texts
        # ... and when read back from the message after a restart
        _, query = _query("fav:a:2")
        query.message.reply_markup = vote_buttons(
            "2", "a", quoted_id="1", parent_id="1", quoted_label=texts[0], parent_label=texts[1],
        )
        vote_bot._link_labels.clear()
        links = await vote_bot._links_for("2", query)
        assert [links["quoted_label"], links["parent_label"]] == texts

    @pytest.mark.asyncio
    async def test_item_that_failed_to_send_is_not_pointed_at(self, vote_bot, sample_tweet):
        seen = await self._labels(vote_bot, [
            [self._tweet(sample_tweet, "1")], [self._tweet(sample_tweet, "2", quotes="1")],
        ], fail={"1"})
        assert seen["2"] == ["💬 Vote quoted tweet"]

    @pytest.mark.asyncio
    async def test_pending_shrinks_as_items_go_out(self, vote_bot, sample_tweet):
        left = []

        async def on_sent(item, mid):
            left.append(dict(vote_bot._digest_runs[0].pending))
        await vote_bot.send_daily_digest(
            [[self._tweet(sample_tweet, "1")], [self._tweet(sample_tweet, "2")]],
            delay_seconds=0, on_sent=on_sent,
        )
        assert left == [{"2": 2}, {}]

    @pytest.mark.asyncio
    async def test_cancelled_run_leaves_the_other_runs_pending_alone(self, vote_bot, sample_tweet):
        block = asyncio.Event()

        async def on_sent(item, mid):
            await block.wait()
        groups = [[self._tweet(sample_tweet, "1")], [self._tweet(sample_tweet, "2")]]
        runs = [
            asyncio.create_task(vote_bot.send_daily_digest(groups, delay_seconds=0, on_sent=on_sent))
            for _ in range(2)
        ]
        while len(vote_bot._digest_runs) < 2 or any("1" in r.pending for r in vote_bot._digest_runs):
            await asyncio.sleep(0)
        runs[0].cancel()
        await asyncio.gather(runs[0], return_exceptions=True)
        assert [r.pending for r in vote_bot._digest_runs] == [{"2": 2}]
        block.set()
        await runs[1]
        assert vote_bot._digest_runs == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed_save", [False, True])
    async def test_label_survives_vote_after_restart(self, vote_bot, failed_save):
        from src.feedback_flow import vote_buttons
        vote_bot.lookup_message_callback = AsyncMock(return_value={
            "item_id": "42", "raw_data": {"referenced_tweets": [{"type": "quoted", "id": "777"}]},
        })
        label = "💬 Quoted tweet is #5 below"
        grace, _, release = _gate_vote_flow(vote_bot, RuntimeError("db down"))
        update, query = _query("vote:42:up:1")
        query.message.reply_markup = vote_buttons("42", "alice", quoted_id="777", quoted_label=label)
        await vote_bot._handle_feedback(update, MagicMock())
        if failed_save:
            task = vote_bot._pending_feedback["42"]["task"]
            grace.set(); release.set()
            await task
            edit = vote_bot.application.bot.edit_message_reply_markup
        else:
            update, query = _query("undo:42")  # this one carries the voted keyboard
            await vote_bot._handle_feedback(update, MagicMock())
            edit = query.edit_message_reply_markup
        await _settle(vote_bot)
        assert edit.call_args[1]["reply_markup"].inline_keyboard[-1][0].text == label

    @pytest.mark.asyncio
    async def test_undo_keeps_label(self, vote_bot, sample_tweet):
        await self._labels(vote_bot, [
            [self._tweet(sample_tweet, "1", quotes="2")], [self._tweet(sample_tweet, "2")],
        ])
        mid = next(m for m, i in vote_bot._message_items.items() if i == "1")
        update, _ = _query("vote:1:up:1", message_id=mid)
        await vote_bot._handle_feedback(update, MagicMock())
        update, query = _query("undo:1", message_id=mid)
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].text == "💬 Quoted tweet is #2 below"

    @pytest.mark.asyncio
    async def test_fav_after_restart_keeps_label_from_message(self, vote_bot):
        from src.feedback_flow import vote_buttons
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        vote_bot.lookup_message_callback = AsyncMock(return_value={
            "item_id": "42", "raw_data": {"referenced_tweets": [{"type": "quoted", "id": "777"}]},
        })
        update, query = _query("fav:alice:42")
        query.message.reply_markup = vote_buttons(
            "42", "alice", quoted_id="777", quoted_label="💬 Quoted tweet is #5 below",
        )
        await vote_bot._handle_feedback(update, MagicMock())
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].text == "💬 Quoted tweet is #5 below"


class TestRetweetHeader:
    def test_retweeted_by_header_and_original_author(self, bot, sample_retweet):
        msg = bot._format_tweet_message(sample_retweet)
        assert "🔁 retweeted by <b>@someuser</b>" in msg
        assert "<b>@vitalikbuterin</b>" in msg
        assert "status/444555000" in msg

    def test_db_row_falls_back_to_raw_data(self, bot, sample_retweet):
        row = {k: v for k, v in sample_retweet.items() if k != "retweeted_by"}
        assert "retweeted by <b>@someuser</b>" in bot._format_tweet_message(row)

    def test_legacy_row_shows_via_original(self, bot, sample_tweet):
        legacy = dict(sample_tweet, is_retweet=True,
                      raw_data={"retweeted_from": {"author_username": "orig"}})
        assert "🔁 via <b>@orig</b>" in bot._format_tweet_message(legacy)

    @pytest.mark.asyncio
    async def test_retweet_message_buttons_target_original(self, vote_bot, sample_retweet):
        await vote_bot.send_tweet(sample_retweet)
        rows = vote_bot.application.bot.send_message.call_args[1]["reply_markup"].inline_keyboard
        assert rows[0][1].callback_data == "vote:444555000:up:1"
        assert rows[1][0].callback_data == "fav:vitalikbuterin:444555000"


class TestLikeRetweetLink:
    @pytest.mark.asyncio
    async def test_pasted_retweet_link_votes_on_original(self, vote_bot, sample_retweet):
        vote_bot.like_tweet_callback = AsyncMock(return_value=sample_retweet)
        msg = MagicMock(); msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg
        await vote_bot._like_tweets(update, ["https://x.com/someuser/status/444555666"])
        await _settle(vote_bot)
        vote_bot.like_tweet_callback.assert_awaited_once_with("444555666")
        assert vote_bot._message_items[555] == "444555000"
        assert vote_bot._tweet_authors["444555000"] == "vitalikbuterin"


def _linked_tweet(sample_tweet, urls):
    t = dict(sample_tweet)
    t["raw_data"] = dict(sample_tweet["raw_data"], entities={"urls": urls})
    return t


class TestLinkPreviews:
    EXT = {
        "url": "https://t.co/abc", "expanded_url": "https://example.com/post?x=1&y=2",
        "unwound_url": "https://example.com/post?x=1&y=2", "display_url": "example.com/post",
        "title": "A <great> post", "description": "Why it matters & more",
    }
    MEDIA = {"url": "https://t.co/pic", "expanded_url": "https://twitter.com/test/status/1/photo/1",
             "display_url": "pic.twitter.com/xyz"}

    def test_tco_expanded_to_anchor_and_card_rendered(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [self.EXT])
        t["text"] = "Read this https://t.co/abc"
        msg = bot._format_tweet_message(t)
        assert "https://t.co/abc" not in msg
        assert '<a href="https://example.com/post?x=1&amp;y=2">example.com/post</a>' in msg
        assert "🔗 <a href=\"https://example.com/post?x=1&amp;y=2\"><b>A &lt;great&gt; post</b></a>" in msg
        assert "<i>Why it matters &amp; more</i>" in msg

    def test_media_link_dropped(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [self.MEDIA])
        t["text"] = "look https://t.co/pic"
        msg = bot._format_tweet_message(t)
        assert "t.co/pic" not in msg and "pic.twitter.com" not in msg
        assert "🔗" not in msg

    def test_x_link_without_title_has_no_card(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [{"url": "https://t.co/q", "expanded_url": "https://x.com/a/status/9",
                                         "display_url": "x.com/a/status/9", "title": "X"}])
        t["text"] = "see https://t.co/q"
        msg = bot._format_tweet_message(t)
        assert '<a href="https://x.com/a/status/9">x.com/a/status/9</a>' in msg
        assert "🔗" not in msg

    def test_long_description_truncated_and_two_cards_max(self, bot, sample_tweet):
        urls = [dict(self.EXT, url=f"https://t.co/{i}", title=f"T{i}", description="d" * 500) for i in range(3)]
        t = _linked_tweet(sample_tweet, urls)
        msg = bot._format_tweet_message(t)
        assert msg.count("🔗") == 2
        assert "d" * 200 + "…" in msg and "d" * 201 not in msg

    def test_like_and_thread_messages_also_expand(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [self.EXT]); t["text"] = "x https://t.co/abc"
        assert "example.com/post</a>" in bot._format_like_message(t)
        assert "🔗" in bot._format_like_message(t)
        assert "example.com/post</a>" in bot._format_thread_message([t])

    def test_no_entities_unchanged(self, bot, sample_tweet):
        assert sample_tweet["text"] in bot._format_tweet_message(sample_tweet)


class TestLinkPreviewSafety:
    LINK = {"url": "https://t.co/abc", "expanded_url": 'https://ex.com/p?a=1&copy=2&q="x"',
            "display_url": "ex.com/p", "title": "T", "description": "D"}

    def test_url_not_unescaped_and_quotes_escaped(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [self.LINK]); t["text"] = "see https://t.co/abc"
        msg = bot._format_tweet_message(t)
        assert 'href="https://ex.com/p?a=1&amp;copy=2&amp;q=&quot;x&quot;"' in msg
        assert "©" not in msg

    def test_cards_dropped_when_message_would_exceed_limit(self, bot, sample_tweet):
        from src.bot.constants import TELEGRAM_MESSAGE_LIMIT
        long_link = dict(self.LINK, description="d" * 300)
        t = _linked_tweet(sample_tweet, [long_link]); t["text"] = "x" * 3850 + " https://t.co/abc"
        msg = bot._format_tweet_message(t)
        assert len(msg) <= TELEGRAM_MESSAGE_LIMIT
        assert "🔗" not in msg  # no room even for the bare title card
        # a shorter tweet gets the title but not the description
        t["text"] = "x" * 3700 + " https://t.co/abc"
        msg = bot._format_tweet_message(t)
        assert len(msg) <= TELEGRAM_MESSAGE_LIMIT and "🔗" in msg and "<i>" not in msg

    def test_title_capped(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [dict(self.LINK, title="t" * 300)])
        msg = bot._format_tweet_message(t)
        assert "t" * 120 + "…" in msg and "t" * 121 not in msg

    def test_thread_text_uses_url_escaper(self, bot, sample_tweet):
        t = _linked_tweet(sample_tweet, [self.LINK]); t["text"] = "see https://t.co/abc"
        assert 'href="https://ex.com/p?a=1&amp;copy=2&amp;q=&quot;x&quot;"' in bot._format_thread_message([t])


def _reply_tweet(sample_tweet, parent_text="The original proposal & its tradeoffs", parent_id="7"):
    t = dict(sample_tweet, item_id="42", text="@bob agreed, this is the way",
             url="https://twitter.com/vitalikbuterin/status/42")
    t["reply_to"] = {"author_username": "bob", "author_name": "Bob",
                     "text": parent_text, "item_id": parent_id}
    t["raw_data"] = dict(sample_tweet["raw_data"], reply_to=t["reply_to"],
                         referenced_tweets=[{"type": "replied_to", "id": parent_id}])
    return t


class TestReplyBlock:
    def test_parent_quoted_above_reply_text(self, bot, sample_tweet):
        msg = bot._format_tweet_message(_reply_tweet(sample_tweet))
        assert "↩️ replying to <b>@bob</b>" in msg
        assert "┃ The original proposal &amp; its tradeoffs" in msg
        assert msg.index("┃ The original") < msg.index("@bob agreed")

    def test_parent_clipped(self, bot, sample_tweet):
        msg = bot._format_tweet_message(_reply_tweet(sample_tweet, parent_text="y" * 400))
        assert "┃ " + "y" * 300 + "…" in msg
        assert "y" * 301 not in msg

    def test_hide_parent_keeps_only_header(self, bot, sample_tweet):
        msg = bot._format_tweet_message(_reply_tweet(sample_tweet), hide_parent=True)
        assert "↩️ replying to <b>@bob</b>" in msg
        assert "┃" not in msg

    def test_own_thread_continuation_has_no_reply_header(self, bot, sample_tweet):
        t = _reply_tweet(sample_tweet)
        t["reply_to"]["author_username"] = "VitalikButerin"
        assert "replying to" not in bot._format_tweet_message(t, hide_parent=True)
        assert "replying to <b>@VitalikButerin</b>" in bot._format_tweet_message(t)

    def test_header_only_when_parent_text_unknown(self, bot, sample_tweet):
        t = _reply_tweet(sample_tweet)
        t["reply_to"] = None
        t["raw_data"]["reply_to"] = None
        msg = bot._format_tweet_message(t)
        assert "replying to" not in msg

    def test_like_message_shows_parent(self, bot, sample_tweet):
        msg = bot._format_like_message(_reply_tweet(sample_tweet))
        assert "↩️ replying to <b>@bob</b>" in msg and "┃ The original" in msg

    def test_plain_tweet_unchanged(self, bot, sample_tweet):
        assert "replying to" not in bot._format_tweet_message(sample_tweet)


class TestReplyBudget:
    def test_long_reply_keeps_parent_header_only(self, bot, sample_tweet):
        t = _reply_tweet(sample_tweet, parent_text="p" * 300)
        t["text"] = "r" * 3800
        msg = bot._format_tweet_message(t, position=(1, 20))
        assert len(msg) <= 4096
        assert "replying to <b>@bob</b>" in msg
        assert "┃ ppp" not in msg
        assert "r" * 3800 in msg

    def test_long_reply_drops_quoted_block_before_own_text(self, bot, sample_tweet):
        t = _reply_tweet(sample_tweet)
        t["text"] = "r" * 3900
        t["quoted_tweet"] = {"author_username": "q", "text": "quoted " * 30, "item_id": "9"}
        msg = bot._format_tweet_message(t)
        assert len(msg) <= 4096
        assert "┃ <b>@q:</b>" not in msg  # too little room left to be worth showing
        assert "r" * 3900 in msg

    def test_uneven_escaping_still_finds_a_fitting_clip(self, bot):
        t = {"quoted_tweet": {"author_username": "q", "text": "a" * 300 + "&" * 300, "item_id": "9"}}
        block = bot._quoted_block(t, 400)
        assert block and len(block) <= 400 and "a" * 300 in block

    def test_exactly_the_floor_fits(self, bot):
        from src.bot.formatting import MIN_QUOTE_CHARS
        t = {"quoted_tweet": {"author_username": "q", "text": "b" * 1000, "item_id": "9"}}
        exact = len(bot._quoted_block({"quoted_tweet": dict(t["quoted_tweet"], text="b" * MIN_QUOTE_CHARS + "…")}))
        assert bot._quoted_block(t, exact).split("┃ ")[-1] == "b" * MIN_QUOTE_CHARS + "…"
        assert bot._quoted_block(t, exact - 1) == ""

    def test_long_quote_is_shortened_not_dropped(self, bot, sample_tweet):
        t = dict(sample_tweet, text="own post & more\n" * 140)  # ~2300 chars
        t["quoted_tweet"] = {"author_username": "KimonSh", "text": "line <of> quote\n" * 200, "item_id": "9"}
        msg = bot._format_tweet_message(t, position=(3, 20))
        assert len(msg) <= 4096
        assert "┃ <b>@KimonSh:</b>" in msg and "┃ line &lt;of&gt; quote" in msg
        assert "…" in msg
        assert msg.count("own post &amp; more") == 140  # the post itself stays whole
        assert "❤️" in msg

    def test_oversized_text_is_clipped_last(self, bot, sample_tweet):
        t = _reply_tweet(sample_tweet)
        t["text"] = "word & " * 900  # escapes to > 4096
        msg = bot._format_tweet_message(t)
        assert len(msg) <= 4096
        assert msg.count("&amp;") > 340 and "…" in msg  # ~4096 / len("word &amp; ")
        assert "<" not in msg.split("View Tweet</a>")[1].split("❤️")[0].replace("<b>", "").replace("</b>", "")

    def test_like_message_budgeted_too(self, bot, sample_tweet):
        t = _reply_tweet(sample_tweet, parent_text="p" * 300)
        t["text"] = "r" * 3900
        assert len(bot._format_like_message(t)) <= 4096

    def test_short_messages_unchanged(self, bot, sample_tweet, sample_quote_tweet):
        msg = bot._format_tweet_message(sample_quote_tweet)
        assert "┃ <b>@vitalikbuterin:</b>" in msg and "This is a great analysis!" in msg
        assert "❤️ 300" in msg


class TestConversationHeader:
    def test_single_author_is_thread(self, bot):
        group = [{"author_username": "alice"}, {"author_username": "alice"}]
        assert "🧵 <b>Thread by @alice</b> (2 tweets in this batch)" in bot._group_header(group)

    def test_multiple_authors_is_conversation(self, bot):
        group = [{"author_username": "bob"}, {"author_username": "alice"}, {"author_username": "bob"}]
        header = bot._group_header(group)
        assert "💬 <b>Conversation</b> @bob, @alice (3 tweets in this batch)" in header

    @pytest.mark.asyncio
    async def test_digest_hides_parent_shown_in_same_group(self, vote_bot, sample_tweet):
        parent = dict(sample_tweet, item_id="7", author_username="bob",
                      url="https://twitter.com/bob/status/7")
        reply = _reply_tweet(sample_tweet)
        await vote_bot.send_daily_digest([[parent, reply]], delay_seconds=0)
        texts = [c[1]["text"] for c in vote_bot.application.bot.send_message.call_args_list]
        # intro, group header, parent, reply
        assert "Conversation</b> @bob, @vitalikbuterin" in texts[1]
        assert "┃" not in texts[3] and "replying to <b>@bob</b>" in texts[3]

    @pytest.mark.asyncio
    async def test_digest_quotes_parent_not_in_group(self, vote_bot, sample_tweet):
        await vote_bot.send_daily_digest([[_reply_tweet(sample_tweet)]], delay_seconds=0)
        text = vote_bot.application.bot.send_message.call_args[1]["text"]
        assert "┃ The original proposal" in text


class TestParentTweetVote:
    @pytest.mark.asyncio
    async def test_reply_gets_parent_row(self, vote_bot, sample_tweet):
        await vote_bot.send_tweet(_reply_tweet(sample_tweet))
        rows = vote_bot.application.bot.send_message.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].callback_data == "qt:7"
        assert rows[-1][0].text == "↩️ Vote parent tweet"
        assert vote_bot._parent_items["42"] == "7"

    @pytest.mark.asyncio
    async def test_fav_rerender_keeps_parent_row(self, vote_bot, sample_tweet):
        await vote_bot.send_tweet(_reply_tweet(sample_tweet))
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        update, query = _query("fav:vitalikbuterin:42")
        await vote_bot._handle_feedback(update, MagicMock())
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert rows[-1][0].callback_data == "qt:7"
        vote_bot.lookup_message_callback.assert_not_awaited()  # memory served it

    @pytest.mark.asyncio
    async def test_undo_recovers_parent_row_from_db_after_restart(self, vote_bot):
        vote_bot.lookup_message_callback = AsyncMock(return_value={
            "item_id": "42", "raw_data": {"referenced_tweets": [
                {"type": "quoted", "id": "5"}, {"type": "replied_to", "id": "7"},
            ]},
        })
        update, query = _query("vote:42:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        update, query = _query("undo:42")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert [r[0].callback_data for r in rows[-2:]] == ["qt:5", "qt:7"]
        assert vote_bot.lookup_message_callback.await_count == 1

    @pytest.mark.asyncio
    async def test_posted_parent_carries_its_own_parent_row(self, vote_bot, sample_tweet):
        grandparent_reply = _reply_tweet(sample_tweet, parent_id="3")
        grandparent_reply["item_id"] = "7"
        vote_bot.like_tweet_callback = AsyncMock(return_value=grandparent_reply)
        vote_bot.mark_sent_callback = AsyncMock()
        update, query = _query("qt:7")
        await vote_bot._handle_feedback(update, MagicMock())
        kwargs = vote_bot.application.bot.send_message.call_args[1]
        assert "┃ The original proposal" in kwargs["text"]
        assert kwargs["reply_markup"].inline_keyboard[-1][0].callback_data == "qt:3"


class TestEditReasonAcrossRestart:
    """✏️ then a restart then a typed reply: the reason still lands on its vote."""

    @staticmethod
    def _edit_mode_prompt(item_id="42", vote=None, keyboard=True, message_id=555, voted=100):
        from src.feedback_flow import Vote, reason_edit_text, reason_prompt_buttons
        text = reason_edit_text(vote or Vote("up", 1), "guess")
        return SimpleNamespace(
            message_id=message_id,
            text=text.replace("<i>", "").replace("</i>", ""),
            reply_markup=reason_prompt_buttons(item_id, voted) if keyboard else None,
        )

    @staticmethod
    def _reply(replied, text="my own words"):
        msg = MagicMock()
        msg.text = text
        msg.chat_id = 12345
        msg.reply_to_message = replied
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg
        return update, msg

    @pytest.mark.asyncio
    async def test_edit_keeps_prompt_text_and_keyboard(self, vote_bot):
        from src.feedback_flow import Vote, parse_reason_prompt
        vote_bot._item_prompts["42"] = (555, "guess")
        vote_bot._reason_prompts[555] = "42"
        vote_bot._prompt_meta["42"] = PromptMeta(Vote("up", 2), 100, False)
        update, query = _query("rsn_edit:42", message_id=555)
        await vote_bot._handle_feedback(update, MagicMock())
        args, kwargs = query.edit_message_text.call_args
        plain = args[0].replace("<i>", "").replace("</i>", "")
        assert parse_reason_prompt(plain) == (Vote("up", 2), "guess")
        assert "Reply to this message" in plain
        assert [b.callback_data for b in kwargs["reply_markup"].inline_keyboard[0]] == [
            "rsn_ok:42:100", "rsn_edit:42:100", "rsn_skip:42:100",
        ]

    @pytest.mark.asyncio
    async def test_reply_after_restart_saves_reason(self, vote_bot):
        from src.feedback_flow import Vote
        update, msg = self._reply(self._edit_mode_prompt(vote=Vote("down", 1)))
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "my own words", vote="down", strength=1, message_id=100,
        )
        vote_bot.note_callback.assert_not_awaited()
        msg.reply_text.assert_awaited_once_with("✅ Reason saved.")

    @pytest.mark.asyncio
    async def test_reply_to_open_prompt_after_restart_saves_reason(self, vote_bot):
        from src.feedback_flow import Vote, reason_prompt_buttons, reason_prompt_text
        replied = SimpleNamespace(
            message_id=555,
            text=reason_prompt_text(Vote("up", 1), "guess").replace("<i>", "").replace("</i>", ""),
            reply_markup=reason_prompt_buttons("42", 100),
        )
        update, _ = self._reply(replied)
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "my own words", vote="up", strength=1, message_id=100,
        )

    @pytest.mark.asyncio
    async def test_legacy_keyboard_asks_to_tap_edit_again(self, vote_bot):
        update, msg = self._reply(self._edit_mode_prompt(voted=None))
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()
        assert "Tap ✏️" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_edit_on_legacy_prompt_keeps_legacy_keyboard(self, vote_bot):
        from src.feedback_flow import Vote, reason_prompt_text
        update, query = _query("rsn_edit:42", message_id=555)
        query.message.text = reason_prompt_text(Vote("up", 1), "guess").replace("<i>", "").replace("</i>", "")
        query.message.reply_to_message = SimpleNamespace(message_id=100)
        await vote_bot._handle_feedback(update, MagicMock())
        kb = query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0]
        # Unlinked adoption: no voted id, which would mark it linking-era
        assert kb[0].callback_data == "rsn_ok:42"
        assert vote_bot._prompt_meta["42"].voted_message_id == 100  # still matched in-process

    @pytest.mark.asyncio
    async def test_reply_without_keyboard_is_not_captured(self, vote_bot):
        vote_bot.capture_text_callback = AsyncMock()
        update, msg = self._reply(self._edit_mode_prompt(keyboard=False))
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()
        vote_bot.note_callback.assert_not_awaited()
        assert "Tap ✏️" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_reply_to_outdated_prompt(self, vote_bot):
        vote_bot._item_prompts["42"] = (777, "newer")
        vote_bot._reason_prompts[777] = "42"
        update, msg = self._reply(self._edit_mode_prompt())
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()
        assert "Outdated" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_reply_after_revote(self, vote_bot):
        from src.feedback_flow import Vote
        vote_bot._item_votes["42"] = Vote("down", 1)
        update, msg = self._reply(self._edit_mode_prompt())
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()
        assert "vote changed" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_reply_to_closed_prompt(self, vote_bot):
        vote_bot._mark_prompt_closed(555)
        update, msg = self._reply(self._edit_mode_prompt())
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", [
        "👍 ✅ timing", "👎 (no reason)", "✔ (no reason)",
        "✏️ Reply to this message with your reason.", "⌛ This vote changed; reason not saved.",
        "⚠️ This vote didn't save, so neither did its reason. Please vote again.",
    ])
    async def test_reply_to_unlinked_closed_prompt_saves_nothing(self, vote_bot, text):
        update, msg = self._reply(
            SimpleNamespace(message_id=555, text=text, reply_markup=None), text="see https://example.com/why",
        )
        assert await vote_bot._handle_text_signals(update)
        vote_bot.reason_confirm_callback.assert_not_awaited()
        vote_bot.note_callback.assert_not_awaited()
        assert "nothing was saved" in msg.reply_text.await_args.args[0]


class TestEditSavedReason:
    """A reply to a confirmed reason rewrites it on the vote it was for."""

    LINK = {"id": 7, "item_id": "42", "value": "up", "strength": 2, "is_latest": True}

    @pytest.fixture
    def bot(self, vote_bot):
        vote_bot.link_prompt_callback = AsyncMock()
        vote_bot.prompt_vote_callback = AsyncMock(return_value=dict(self.LINK))
        return vote_bot

    async def _reply(self, bot, text="🔥 ✅ timing"):
        update, msg = TestEditReasonAcrossRestart._reply(
            SimpleNamespace(message_id=555, text=text, reply_markup=None), text="a <better> reason",
        )
        assert await bot._handle_text_signals(update)
        bot.note_callback.assert_not_awaited()
        return msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["🔥 ✅ timing", "🔥 (no reason)"])
    async def test_linked_reason_is_replaced(self, bot, text):
        assert await self._reply(bot, text) == "✅ Reason updated."
        bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "a <better> reason", signal_id=7, require_latest=True,
        )
        edit = bot.application.bot.edit_message_text.call_args.kwargs
        assert edit["message_id"] == 555
        assert edit["text"] == "🔥 ✅ <i>a &lt;better&gt; reason</i>"

    @pytest.mark.asyncio
    async def test_superseded_vote_is_left_alone(self, bot):
        bot.prompt_vote_callback.return_value["is_latest"] = False
        assert "vote changed" in await self._reply(bot)
        bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_vote_superseded_at_write_time(self, bot):
        bot.reason_confirm_callback.return_value = False
        assert "vote changed" in await self._reply(bot)
        bot.application.bot.edit_message_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_newer_pending_vote_is_left_alone(self, bot):
        bot._pending_feedback["42"] = {"task": MagicMock(), "message_id": 100}
        assert "vote changed" in await self._reply(bot)
        bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lookup_and_write_errors_ask_to_retry(self, bot):
        bot.reason_confirm_callback.side_effect = RuntimeError("db down")
        assert "retry" in await self._reply(bot)
        bot.prompt_vote_callback.side_effect = RuntimeError("db down")
        assert "Reply again" in await self._reply(bot)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["⌛ Protocol Updates\n\nnews", "👍 ✅ Daily\n\nnews"])
    async def test_item_that_reads_like_a_prompt_still_takes_notes(self, bot, text):
        bot.prompt_vote_callback.return_value = None
        bot.lookup_message_callback.return_value = {"item_id": "42", "author_username": "alice"}
        update, _ = TestEditReasonAcrossRestart._reply(
            SimpleNamespace(message_id=100, text=text, reply_markup=None),
        )
        assert await bot._handle_text_signals(update)
        bot.note_callback.assert_awaited_once_with("42", "my own words", 100)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["👍 ✅ Daily\n\nnews", "alice\n\nsome tweet"])
    async def test_failed_item_lookup_asks_to_retry(self, bot, text):
        bot.prompt_vote_callback.return_value = None
        bot.lookup_message_callback.side_effect = RuntimeError("db down")
        bot._route_plain_message = AsyncMock()
        update, msg = TestEditReasonAcrossRestart._reply(
            SimpleNamespace(message_id=100, text=text, reply_markup=None), text="cf. https://example.com/x",
        )
        await bot._handle_default_message(update, MagicMock())
        bot._route_plain_message.assert_not_awaited()
        bot.note_callback.assert_not_awaited()
        assert "Reply again" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_reaction_ignored_when_lookup_fails(self, bot):
        bot.lookup_message_callback.side_effect = RuntimeError("db down")
        update = MagicMock()
        update.message_reaction.chat.id = 12345
        update.message_reaction.message_id = 100
        await bot._handle_reaction(update, MagicMock())  # no raise
        bot.feedback_callback.assert_not_awaited()

    async def _edit_while(self, bot, during_edit, insert):
        """Confirm in the undo window, then edit; ``during_edit`` runs while
        the edit's Telegram call is in flight. Returns (answer, prompt texts)."""
        import asyncio
        from src.feedback_flow import Vote
        release = asyncio.Event()
        shown = []

        async def grace(delay):
            await release.wait()
        bot._grace_wait = grace
        bot.feedback_callback = insert
        await bot._record_vote("42", Vote("up", 2), 100, source="button", grace=True)
        await _settle(bot)
        await bot._confirm_reason("42", "timing")

        async def edit(**kw):
            if "better" in kw["text"]:
                await during_edit(release)
            shown.append(kw["text"])
        bot.application.bot.edit_message_text = AsyncMock(side_effect=edit)
        answer = await self._reply(bot)
        await _settle(bot)
        return answer, shown

    @staticmethod
    async def _end_window(release):
        import asyncio
        release.set()
        for _ in range(10):
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_insert_fails_while_editing(self, bot):
        insert = AsyncMock(side_effect=RuntimeError("db down"))
        answer, shown = await self._edit_while(bot, self._end_window, insert)
        assert "didn't save" in answer
        assert "better" in shown[0] and "didn't save" in shown[-1]

    @pytest.mark.asyncio
    async def test_insert_succeeds_while_editing(self, bot):
        insert = AsyncMock(return_value=9)
        answer, shown = await self._edit_while(bot, self._end_window, insert)
        assert answer == "✅ Reason updated."
        assert insert.await_args.kwargs["notes"] == "a <better> reason"
        assert len(shown) == 1

    @pytest.mark.asyncio
    async def test_undo_while_editing(self, bot):
        async def undo(release):
            await bot._cancel_vote("42")
        insert = AsyncMock(return_value=9)
        answer, _ = await self._edit_while(bot, undo, insert)
        assert "vote changed" in answer
        insert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reply_to_item_after_restart_is_still_a_note(self, bot):
        bot.prompt_vote_callback.return_value = None
        bot.lookup_message_callback.return_value = {"item_id": "42", "author_username": "alice"}
        update, msg = TestEditReasonAcrossRestart._reply(
            SimpleNamespace(message_id=100, text="alice\n\nsome tweet", reply_markup=None),
        )
        assert await bot._handle_text_signals(update)
        bot.note_callback.assert_awaited_once_with("42", "my own words", 100)

    @pytest.mark.asyncio
    async def test_reason_confirmed_in_undo_window_can_be_edited_then_and_later(self, bot):
        import asyncio
        from src.feedback_flow import Vote
        release = asyncio.Event()

        async def grace(delay):
            await release.wait()
        bot._grace_wait = grace
        bot.feedback_callback = AsyncMock(return_value=9)
        await bot._record_vote("42", Vote("up", 2), 100, source="button", grace=True)
        task = bot._pending_feedback["42"]["task"]
        await _settle(bot)  # prompt 555
        assert await bot._confirm_reason("42", "timing") == "pending"

        assert "undo window" in await self._reply(bot)
        bot.prompt_vote_callback.assert_not_awaited()

        release.set()
        await task
        await _settle(bot)
        assert bot.feedback_callback.await_args.kwargs["notes"] == "a <better> reason"
        bot.link_prompt_callback.assert_awaited_once_with(9, 555)


class TestPromptVoteLink:
    """Prompt → exact vote row, persisted, so recovery never guesses."""

    @pytest.fixture
    def linked_bot(self, vote_bot):
        vote_bot.link_prompt_callback = AsyncMock()
        vote_bot.prompt_vote_callback = AsyncMock(return_value=None)
        return vote_bot

    @pytest.mark.asyncio
    async def test_link_written_once_both_exist(self, linked_bot):
        from src.feedback_flow import Vote
        linked_bot.feedback_callback = AsyncMock(return_value=9)
        await linked_bot._record_vote("42", Vote("up", 1), 100, source="reaction", grace=False)
        await asyncio.gather(*linked_bot._tasks)  # the proposal → prompt (msg 555)
        linked_bot.link_prompt_callback.assert_awaited_once_with(9, 555)
        await linked_bot._link_prompt("42")
        assert linked_bot.link_prompt_callback.await_count == 1

    @pytest.mark.asyncio
    async def test_no_link_for_other_generation_or_failed_write(self, linked_bot):
        from src.feedback_flow import Vote
        linked_bot._item_prompts["42"] = (555, "p")
        linked_bot._prompt_meta["42"] = PromptMeta(Vote("up", 1), 100, False, 2)
        linked_bot._vote_signals["42"] = (1, 9, False)
        await linked_bot._link_prompt("42")
        linked_bot._vote_signals["42"] = (2, None, True)
        await linked_bot._link_prompt("42")
        linked_bot.link_prompt_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_link_failure_is_logged_not_raised(self, linked_bot):
        from src.feedback_flow import Vote
        linked_bot.link_prompt_callback.side_effect = RuntimeError("db down")
        linked_bot._item_prompts["42"] = (555, "p")
        linked_bot._prompt_meta["42"] = PromptMeta(Vote("up", 1), 100, False, 1)
        linked_bot._vote_signals["42"] = (1, 9, False)
        await linked_bot._link_prompt("42")

    @staticmethod
    def _reply_to(replied, text="my own words"):
        msg = MagicMock()
        msg.text = text
        msg.chat_id = 12345
        msg.reply_to_message = replied
        msg.reply_text = AsyncMock()
        update = MagicMock(); update.message = msg
        return update, msg

    @staticmethod
    def _prompt(keyboard=None, edit=True):
        from src.feedback_flow import Vote, reason_edit_text, reason_prompt_text
        fn = reason_edit_text if edit else reason_prompt_text
        return SimpleNamespace(
            message_id=555,
            text=fn(Vote("up", 1), "guess").replace("<i>", "").replace("</i>", ""),
            reply_markup=keyboard,
        )

    @pytest.mark.asyncio
    async def test_typed_reply_after_restart_writes_linked_row(self, linked_bot):
        # Codex's case: a newer vote with the same value/strength/message also
        # matches the latest-vote fields; the link names the old row exactly.
        linked_bot.prompt_vote_callback.return_value = {"id": 7, "item_id": "42", "value": "up", "strength": 1}
        update, msg = self._reply_to(self._prompt(keyboard=None))  # no keyboard needed
        assert await linked_bot._handle_text_signals(update)
        linked_bot.prompt_vote_callback.assert_awaited_once_with(555)
        linked_bot.reason_confirm_callback.assert_awaited_once_with("42", "my own words", signal_id=7, require_latest=True)
        msg.reply_text.assert_awaited_once_with("✅ Reason saved.")

    @pytest.mark.asyncio
    async def test_button_after_restart_writes_linked_row(self, linked_bot):
        linked_bot.prompt_vote_callback.return_value = {"id": 7, "item_id": "42"}
        update, query = _query("rsn_ok:42:100", message_id=555)
        query.message.text = self._prompt(edit=False).text
        query.message.reply_to_message = SimpleNamespace(message_id=100)
        await linked_bot._handle_feedback(update, MagicMock())
        linked_bot.reason_confirm_callback.assert_awaited_once_with("42", "guess", signal_id=7, require_latest=True)

    @pytest.mark.asyncio
    async def test_link_for_other_item_is_ignored(self, linked_bot):
        linked_bot.prompt_vote_callback.return_value = {"id": 7, "item_id": "99"}
        update, query = _query("rsn_ok:42:100", message_id=555)
        query.message.text = self._prompt(edit=False).text
        await linked_bot._handle_feedback(update, MagicMock())
        linked_bot.reason_confirm_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_linking_era_prompt_without_link_is_not_guessed(self, linked_bot):
        # Codex: the linked row was deleted (its link with it); a newer
        # identical vote must not receive the old prompt's reason.
        from src.feedback_flow import reason_prompt_buttons
        update, msg = self._reply_to(self._prompt(keyboard=reason_prompt_buttons("42", 100)))
        assert await linked_bot._handle_text_signals(update)
        linked_bot.reason_confirm_callback.assert_not_awaited()
        assert "Couldn't recover this reason prompt" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_lookup_error_is_retryable_not_a_fallback(self, linked_bot):
        from src.feedback_flow import reason_prompt_buttons
        linked_bot.prompt_vote_callback.side_effect = RuntimeError("db down")
        update, msg = self._reply_to(self._prompt(keyboard=reason_prompt_buttons("42", 100)))
        assert await linked_bot._handle_text_signals(update)
        linked_bot.reason_confirm_callback.assert_not_awaited()
        assert "again in a moment" in msg.reply_text.await_args.args[0]
        assert 555 not in linked_bot._reason_prompts and 555 not in linked_bot._closed_prompts
        # recovers once the DB is back
        linked_bot.prompt_vote_callback.side_effect = None
        linked_bot.prompt_vote_callback.return_value = {"id": 7, "item_id": "42", "is_latest": True}
        update, _ = self._reply_to(self._prompt(keyboard=reason_prompt_buttons("42", 100)))
        assert await linked_bot._handle_text_signals(update)
        linked_bot.reason_confirm_callback.assert_awaited_once_with("42", "my own words", signal_id=7, require_latest=True)

    @pytest.mark.asyncio
    async def test_button_lookup_error_keeps_prompt_open(self, linked_bot):
        linked_bot.prompt_vote_callback.side_effect = RuntimeError("db down")
        update, query = _query("rsn_ok:42:100", message_id=555)
        query.message.text = self._prompt(edit=False).text
        await linked_bot._handle_feedback(update, MagicMock())
        linked_bot.reason_confirm_callback.assert_not_awaited()
        query.edit_message_text.assert_not_awaited()
        query.message.reply_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_linked_row_superseded_by_newer_vote(self, linked_bot):
        linked_bot.prompt_vote_callback.return_value = {"id": 7, "item_id": "42", "is_latest": False}
        update, msg = self._reply_to(self._prompt(keyboard=None))
        assert await linked_bot._handle_text_signals(update)
        linked_bot.reason_confirm_callback.assert_not_awaited()
        assert "vote changed" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_skip_on_superseded_prompt_still_closes_it(self, linked_bot):
        linked_bot.prompt_vote_callback.return_value = {"id": 7, "item_id": "42", "is_latest": False}
        update, query = _query("rsn_skip:42:100", message_id=555)
        query.message.text = self._prompt(edit=False).text
        await linked_bot._handle_feedback(update, MagicMock())
        assert "(no reason)" in query.edit_message_text.call_args.args[0]

    @pytest.mark.asyncio
    async def test_legacy_button_still_uses_reply_parent(self, linked_bot):
        # Pre-deploy prompt (no voted id), no link: PR #14's matching
        update, query = _query("rsn_ok:42", message_id=555)
        query.message.text = self._prompt(edit=False).text
        query.message.reply_to_message = SimpleNamespace(message_id=100)
        await linked_bot._handle_feedback(update, MagicMock())
        linked_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "guess", vote="up", strength=1, message_id=100,
        )

    @pytest.mark.asyncio
    async def test_unprovable_prompt_asks_for_edit_and_stays_unadopted(self, linked_bot):
        from src.feedback_flow import reason_prompt_buttons
        update, msg = self._reply_to(self._prompt(keyboard=reason_prompt_buttons("42")))  # legacy, no id
        assert await linked_bot._handle_text_signals(update)
        linked_bot.reason_confirm_callback.assert_not_awaited()
        assert "Tap ✏️" in msg.reply_text.await_args.args[0]
        assert 555 not in linked_bot._reason_prompts and "42" not in linked_bot._item_prompts


class TestLinkedReasonStaysCurrent:
    @pytest.fixture
    def linked_bot(self, vote_bot):
        vote_bot.link_prompt_callback = AsyncMock()
        vote_bot.prompt_vote_callback = AsyncMock(
            return_value={"id": 9, "item_id": "42", "is_latest": True}
        )
        vote_bot._link_retry_wait = AsyncMock()
        return vote_bot

    @pytest.mark.asyncio
    async def test_newer_vote_after_edit_rejects_reason(self, linked_bot):
        # Codex: ✏️ adopts (vote 9 is latest), then vote 10 arrives from the
        # MCP server, then the reply. The write is conditional at write time.
        from src.feedback_flow import Vote, reason_prompt_text
        update, query = _query("rsn_edit:42:100", message_id=555)
        query.message.text = reason_prompt_text(Vote("up", 1), "guess").replace("<i>", "").replace("</i>", "")
        await linked_bot._handle_feedback(update, MagicMock())
        assert linked_bot._prompt_meta["42"].signal_id == 9

        linked_bot.reason_confirm_callback.return_value = False  # DB: 9 is no longer latest
        msg = MagicMock(); msg.text = "mine"; msg.chat_id = 12345
        msg.reply_to_message = SimpleNamespace(message_id=555); msg.reply_text = AsyncMock()
        reply = MagicMock(); reply.message = msg
        assert await linked_bot._handle_text_signals(reply)
        linked_bot.reason_confirm_callback.assert_awaited_once_with(
            "42", "mine", signal_id=9, require_latest=True,
        )
        assert "changed or was removed" in msg.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_link_write_retried_then_succeeds(self, linked_bot):
        linked_bot.link_prompt_callback.side_effect = [RuntimeError("blip"), RuntimeError("blip"), None]
        assert await linked_bot._write_link("42", 9, 555)
        assert linked_bot.link_prompt_callback.await_count == 3
        assert linked_bot._link_retry_wait.await_count == 2

    @pytest.mark.asyncio
    async def test_link_write_gives_up_after_bounded_attempts(self, linked_bot, caplog):
        linked_bot.link_prompt_callback.side_effect = RuntimeError("down")
        assert not await linked_bot._write_link("42", 9, 555)
        assert linked_bot.link_prompt_callback.await_count == 3
        assert any("after 3 attempts" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_link_does_not_block_the_vote_path(self, linked_bot):
        from src.feedback_flow import Vote
        gate = asyncio.Event()

        async def slow_link(*a):
            await gate.wait()
        linked_bot.link_prompt_callback.side_effect = slow_link
        linked_bot._item_prompts["42"] = (555, "p")
        linked_bot._prompt_meta["42"] = PromptMeta(Vote("up", 1), 100, False, 1)
        linked_bot._vote_signals["42"] = (1, 9, False)
        await asyncio.wait_for(linked_bot._link_prompt("42"), 0.5)  # returns at once
        gate.set()
        await asyncio.gather(*linked_bot._tasks)
        linked_bot.link_prompt_callback.assert_awaited_once_with(9, 555)

class TestDigestDelivery:
    @pytest.mark.asyncio
    async def test_on_sent_fires_per_item_before_next_send(self, vote_bot, sample_tweet):
        from unittest.mock import AsyncMock
        order = []
        vote_bot.application.bot.send_message = AsyncMock(
            side_effect=lambda **kw: order.append("send") or SimpleNamespace(message_id=len(order))
        )

        async def on_sent(item, mid):
            order.append(("sent", item["item_id"]))
        a = dict(sample_tweet, item_id="a", content_type="blog_post", title="A", url="https://e.com/a")
        b = dict(sample_tweet, item_id="b", content_type="blog_post", title="B", url="https://e.com/b")
        await vote_bot.send_daily_digest([[a], [b]], delay_seconds=0, on_sent=on_sent)
        # intro, a, mark a, b, mark b
        assert order == ["send", "send", ("sent", "a"), "send", ("sent", "b")]

    @pytest.mark.asyncio
    async def test_header_failure_does_not_abort(self, vote_bot, sample_tweet):
        from unittest.mock import AsyncMock
        calls = {"n": 0}

        async def send(**kw):
            calls["n"] += 1
            if "Daily Tweet Digest" in kw["text"] or "Thread" in kw["text"] or "Conversation" in kw["text"]:
                raise RuntimeError("header rejected")
            return SimpleNamespace(message_id=calls["n"])
        vote_bot.application.bot.send_message = AsyncMock(side_effect=send)
        seen = []

        async def on_sent(item, mid):
            seen.append(item["item_id"])
        a = dict(sample_tweet, item_id="a", content_type="blog_post", title="A", url="https://e.com/a")
        b = dict(sample_tweet, item_id="b", content_type="blog_post", title="B", url="https://e.com/b")
        results = await vote_bot.send_daily_digest([[a, b]], delay_seconds=0, on_sent=on_sent)
        assert seen == ["a", "b"] and all(m for _, m in results)

    @pytest.mark.asyncio
    async def test_on_sent_error_does_not_abort(self, vote_bot, sample_tweet):
        async def on_sent(item, mid):
            raise RuntimeError("db down")
        a = dict(sample_tweet, item_id="a", content_type="blog_post", title="A", url="https://e.com/a")
        b = dict(sample_tweet, item_id="b", content_type="blog_post", title="B", url="https://e.com/b")
        results = await vote_bot.send_daily_digest([[a], [b]], delay_seconds=0, on_sent=on_sent)
        assert [m for _, m in results] == [555, 555]


class TestCancelDuringWrite:
    """A vote whose insert already started is waited for, never cancelled:
    the worker thread would commit it anyway, untracked."""

    @pytest.mark.asyncio
    async def test_reaction_retract_waits_for_inflight_write(self, vote_bot):
        from src.feedback_flow import Vote
        entered, release = asyncio.Event(), asyncio.Event()
        order = []

        async def slow_insert(**kw):
            entered.set()
            await release.wait()
            order.append("insert")
            return 7
        vote_bot.feedback_callback = AsyncMock(side_effect=slow_insert)

        async def retract(item_id, message_id):
            order.append("retract")
            return {"removed": 0, "latest": None}
        vote_bot.retract_vote_callback = AsyncMock(side_effect=retract)
        vote_bot._grace_wait = AsyncMock()  # undo window ends at once

        await vote_bot._record_vote("42", Vote("up", 1), 100, source="button", grace=True)
        await asyncio.wait_for(entered.wait(), 1)
        task = vote_bot._pending_feedback["42"]["task"]

        mr = SimpleNamespace(
            chat=SimpleNamespace(id=12345), message_id=100,
            new_reaction=[], old_reaction=[SimpleNamespace(type="emoji", emoji="👍")],
        )
        vote_bot._item_for_message = AsyncMock(return_value="42")
        update = MagicMock(); update.message_reaction = mr
        handler = asyncio.create_task(vote_bot._handle_reaction(update, MagicMock()))
        await asyncio.sleep(0.01)
        assert not task.cancelled() and order == []
        release.set()
        await asyncio.wait_for(handler, 1)
        assert order == ["insert", "retract"]
        assert not task.cancelled()

    @pytest.mark.asyncio
    async def test_cancel_in_undo_window_still_cancels(self, vote_bot):
        from src.feedback_flow import Vote
        gate = asyncio.Event()

        async def wait(delay):
            await gate.wait()
        vote_bot._grace_wait = wait
        await vote_bot._record_vote("42", Vote("up", 1), 100, source="button", grace=True)
        task = vote_bot._pending_feedback["42"]["task"]
        await vote_bot._cancel_vote("42")
        await asyncio.sleep(0)
        assert task.cancelled()
        vote_bot.feedback_callback.assert_not_awaited()


class TestKeyboardOrdering:
    """An older vote's keyboard edit never lands after a newer vote's."""

    @pytest.mark.asyncio
    async def test_new_vote_keyboard_wins_over_inflight_old_edit(self, vote_bot):
        from src.feedback_flow import Vote
        vote_bot._grace_wait = AsyncMock()  # undo window ends at once
        vote_bot.feedback_callback = AsyncMock(return_value=1)
        landed, first_edit_entered, release_first = [], asyncio.Event(), asyncio.Event()

        async def edit(chat_id=None, message_id=None, reply_markup=None):
            labels = [b.text for row in reply_markup.inline_keyboard for b in row]
            if not first_edit_entered.is_set() and not any("Undo" in t for t in labels):
                first_edit_entered.set()  # the old vote's post-save edit
                await release_first.wait()
            landed.append(labels)
        vote_bot.application.bot.edit_message_reply_markup = AsyncMock(side_effect=edit)

        await vote_bot._record_vote("42", Vote("up", 1), 100, source="button", grace=True)
        old_save = vote_bot._pending_feedback["42"]["task"]
        await asyncio.wait_for(first_edit_entered.wait(), 1)  # old edit in flight
        assert "42" not in vote_bot._pending_feedback  # past the point Codex hit
        newer = asyncio.create_task(
            vote_bot._record_vote("42", Vote("down", 1), 100, source="reaction", grace=False)
        )
        await asyncio.sleep(0.01)
        release_first.set()
        await asyncio.wait_for(newer, 1)
        await asyncio.wait_for(old_save, 1)  # the old edit has landed too
        await asyncio.gather(*vote_bot._tasks, return_exceptions=True)
        from src.feedback_flow import voted_buttons
        final = [b.text for row in voted_buttons("42", Vote("down", 1), undo=False).inline_keyboard for b in row]
        assert landed[-1] == final

    @pytest.mark.asyncio
    async def test_stale_generation_edit_is_dropped(self, vote_bot):
        from src.feedback_flow import Vote, voted_buttons
        vote_bot._vote_generation["42"] = 2
        await vote_bot._set_keyboard(100, voted_buttons("42", Vote("up", 1), undo=False), item_id="42", generation=1)
        vote_bot.application.bot.edit_message_reply_markup.assert_not_awaited()
        assert vote_bot._keyboard_locks == {}


class TestAuthorButtonsOrdered:
    @pytest.mark.asyncio
    async def test_favorite_edit_waits_for_inflight_vote_edit_and_renders_current_state(self, vote_bot):
        # Codex: old post-save edit held open, favorite edit completes, old
        # edit lands last. Now the favorite edit queues behind it and renders
        # from the state at its turn.
        from src.feedback_flow import Vote, voted_buttons
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        landed, entered, release = [], asyncio.Event(), asyncio.Event()

        async def bot_edit(chat_id=None, message_id=None, reply_markup=None):
            entered.set()
            await release.wait()
            landed.append(("old", reply_markup))
        vote_bot.application.bot.edit_message_reply_markup = AsyncMock(side_effect=bot_edit)
        vote_bot._item_votes["42"] = Vote("up", 1)
        vote_bot._vote_generation["42"] = 1
        old = asyncio.create_task(vote_bot._set_keyboard(
            100, voted_buttons("42", Vote("up", 1), undo=False), item_id="42", generation=1,
        ))
        await asyncio.wait_for(entered.wait(), 1)

        update, query = _query("fav:alice:42", message_id=100)
        query.edit_message_reply_markup = AsyncMock(
            side_effect=lambda reply_markup=None: landed.append(("fav", reply_markup))
        )
        fav = asyncio.create_task(vote_bot._handle_feedback(update, MagicMock()))
        await asyncio.sleep(0.01)
        assert landed == []  # queued behind the in-flight edit
        release.set()
        await asyncio.gather(old, fav)
        assert [who for who, _ in landed] == ["old", "fav"]
        final = [b.text for row in landed[-1][1].inline_keyboard for b in row]
        assert final == ["👍"]  # voted: the vote keyboard, not a stale unvoted one

    @pytest.mark.asyncio
    async def test_mute_on_unvoted_item_shows_label(self, vote_bot):
        vote_bot.mute_author_callback = AsyncMock(return_value="muted")
        update, query = _query("mute:bob:7", message_id=200)
        await vote_bot._handle_feedback(update, MagicMock())
        markup = query.edit_message_reply_markup.call_args.kwargs["reply_markup"]
        assert any("🔇 @bob" == b.text for row in markup.inline_keyboard for b in row)

# --- owner gate ---

class TestOwnerGate:
    @staticmethod
    def _update(chat_id):
        from unittest.mock import MagicMock
        upd = MagicMock()
        upd.effective_chat = MagicMock(id=chat_id) if chat_id is not None else None
        return upd

    def test_owner_passes(self, bot):
        asyncio.run(bot._gate_owner(self._update(12345), None))

    def test_int_vs_str_chat_id(self, bot):
        assert bot._is_owner_update(self._update(12345))
        assert not bot._is_owner_update(self._update(123456))

    def test_foreign_chat_stopped(self, bot):
        from telegram.ext import ApplicationHandlerStop
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot._gate_owner(self._update(999), None))

    def test_chatless_update_stopped(self, bot):
        from telegram.ext import ApplicationHandlerStop
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot._gate_owner(self._update(None), None))

    def test_foreign_chat_logged_once(self, bot, caplog):
        from telegram.ext import ApplicationHandlerStop
        for _ in range(3):
            with pytest.raises(ApplicationHandlerStop):
                asyncio.run(bot._gate_owner(self._update(999), None))
        assert sum("unauthorized chat 999" in r.message for r in caplog.records) == 1


class TestOwnerGateDispatch:
    """End-to-end through python-telegram-bot's dispatcher: the gate must stop
    commands, callbacks and reactions from other chats before any handler."""

    def _run(self, bot, update_json):
        from telegram import Update, User
        from telegram.ext import Application

        async def go():
            bot.application = Application.builder().token("123:fake").build()
            bot.setup_handlers()
            # Skip network initialisation (get_me) but let dispatch run.
            ptb_bot = bot.application.bot
            ptb_bot._bot_user = User(id=1, is_bot=True, first_name="b", username="b")
            ptb_bot._initialized = True
            bot.application._initialized = True
            update = Update.de_json(update_json, bot.application.bot)
            await bot.application.process_update(update)
        asyncio.run(go())

    def _spy(self, bot, monkeypatch):
        calls = []
        for name in ("_handle_stats", "_handle_feedback", "_handle_reaction",
                     "_handle_default_message", "_handle_feed"):
            async def rec(update, context, _n=name):
                calls.append(_n)
            monkeypatch.setattr(bot, name, rec)
        return calls

    @staticmethod
    def _msg(chat_id, text):
        ent = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
        return {"message_id": 1, "date": 0, "text": text, "entities": ent,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "x"}}

    @pytest.mark.parametrize("chat,expected", [(999, []), (12345, ["_handle_stats"])])
    def test_command(self, bot, monkeypatch, chat, expected):
        calls = self._spy(bot, monkeypatch)
        self._run(bot, {"update_id": 1, "message": self._msg(chat, "/stats")})
        assert calls == expected

    @pytest.mark.parametrize("chat,expected", [(999, []), (12345, ["_handle_default_message"])])
    def test_plain_text(self, bot, monkeypatch, chat, expected):
        calls = self._spy(bot, monkeypatch)
        self._run(bot, {"update_id": 2, "message": self._msg(chat, "hello")})
        assert calls == expected

    @pytest.mark.parametrize("chat,expected", [(999, []), (12345, ["_handle_feedback"])])
    def test_callback(self, bot, monkeypatch, chat, expected):
        calls = self._spy(bot, monkeypatch)
        self._run(bot, {"update_id": 3, "callback_query": {
            "id": "q", "chat_instance": "c", "data": "up:1",
            "from": {"id": chat, "is_bot": False, "first_name": "x"},
            "message": self._msg(chat, "item"),
        }})
        assert calls == expected

    @pytest.mark.parametrize("chat,expected", [(999, []), (12345, ["_handle_reaction"])])
    def test_reaction(self, bot, monkeypatch, chat, expected):
        calls = self._spy(bot, monkeypatch)
        self._run(bot, {"update_id": 4, "message_reaction": {
            "chat": {"id": chat, "type": "private"}, "message_id": 1, "date": 0,
            "user": {"id": chat, "is_bot": False, "first_name": "x"},
            "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}],
        }})
        assert calls == expected


class TestOwnerUserInGroup:
    @staticmethod
    def _update(chat_id, user_id):
        upd = MagicMock()
        upd.effective_chat = SimpleNamespace(id=chat_id)
        upd.effective_user = SimpleNamespace(id=user_id) if user_id is not None else None
        return upd

    def test_group_without_owner_refuses_to_start(self):
        with pytest.raises(ValueError, match="TELEGRAM_OWNER_ID"):
            TelegramCurator(bot_token="fake:token", chat_id="-100")

    def test_private_chat_needs_no_owner(self):
        bot = TelegramCurator(bot_token="fake:token", chat_id="12345")
        assert bot._is_owner_update(self._update(12345, 12345))

    def test_group_with_owner_admits_only_owner(self):
        bot = TelegramCurator(bot_token="fake:token", chat_id="-100", owner_id="7")
        assert bot._is_owner_update(self._update(-100, 7))
        assert not bot._is_owner_update(self._update(-100, 5))
        assert not bot._is_owner_update(self._update(-100, None))  # anonymous reaction
        assert not bot._is_owner_update(self._update(-200, 7))  # owner, wrong chat

    def test_member_rejection_stops_dispatch(self):
        from telegram.ext import ApplicationHandlerStop
        bot = TelegramCurator(bot_token="fake:token", chat_id="-100", owner_id="7")
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(bot._gate_owner(self._update(-100, 5), None))


class TestBelowThreshold:
    def _item(self, item_id, score, title="T", reason=None, **kw):
        return {
            "item_id": item_id, "filter_score": score, "title": title,
            "url": f"https://e.com/{item_id}", "author_username": "e.com",
            "author_name": "Ann", "filter_reason": reason, **kw,
        }

    def test_sorted_best_first_with_score_link_source_reason(self, bot):
        msgs = bot._format_below_threshold([
            self._item("low", 20, "Low"),
            self._item("mid", 42, "Routers <benchmark>", reason="Promotes a product & more"),
        ], 50)
        assert len(msgs) == 1
        text = msgs[0][0]
        assert "Below threshold (50)" in text and "2 not sent" in text
        assert text.index("42") < text.index("20")
        assert '<a href="https://e.com/mid">Routers &lt;benchmark&gt;</a> — Ann' in text
        assert "<i>Promotes a product &amp; more</i>" in text

    def test_article_title_preferred(self, bot):
        item = self._item("a", 30, "raw", article={"title": "Article title"})
        assert "Article title" in bot._format_below_threshold([item], 50)[0][0]

    def test_long_lists_split_under_telegram_limit(self, bot):
        items = [self._item(f"i{n}", 30, "x" * 120, reason="y" * 200) for n in range(40)]
        msgs = bot._format_below_threshold(items, 50)
        assert len(msgs) > 1
        assert all(len(m) <= 4096 for m, _ in msgs)
        assert sum(m.count("<a href=") for m, _ in msgs) == 40
        # Numbers run on across messages, and each message has its own buttons
        labels = [[b.text for row in kb.inline_keyboard for b in row] for _, kb in msgs]
        assert [x for part in labels for x in part] == [str(n) for n in range(1, 41)]
        for (text, _), part in zip(msgs, labels):
            assert all(f"{n}. <b>30</b>" in text for n in part)

    @pytest.mark.asyncio
    async def test_send_skips_empty_and_survives_errors(self, vote_bot):
        vote_bot.application.bot.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        await vote_bot.send_below_threshold([], 50)
        vote_bot.application.bot.send_message.assert_not_awaited()
        await vote_bot.send_below_threshold([self._item("a", 10)], 50)  # logged, not raised
        vote_bot.application.bot.send_message.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_newsletter_command_lists_below_after_items(self, vote_bot):
        good = self._item("g", 80, "Good", content_type="blog_post")
        low = self._item("l", 30, "Low one")
        vote_bot.newsletter_callback = AsyncMock(return_value={
            "entries": 2, "items": [good], "below": [low], "threshold": 50,
        })
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        vote_bot.send_below_threshold = AsyncMock()
        update = MagicMock(); update.message.reply_text = AsyncMock()
        await vote_bot._process_newsletter(update, "https://news.example/issue")
        vote_bot._send_scored_items.assert_awaited_once_with([good])
        vote_bot.send_below_threshold.assert_awaited_once_with([low], 50)

    def test_earlier_count_in_header(self, bot):
        text = bot._format_below_threshold([self._item("a", 30)], 50, earlier=3)[0][0]
        assert "+3 scored earlier, not repeated" in text

    def test_oversized_url_shown_unlinked(self, bot):
        item = self._item("big", 30, "Big one", url="https://e.com/?" + "q=1&" * 5000)
        msgs = bot._format_below_threshold([item], 50)
        assert len(msgs) == 1 and len(msgs[0][0]) < 1000
        assert "Big one" in msgs[0][0] and "<a href" not in msgs[0][0]

    @pytest.mark.asyncio
    async def test_issue_header_counts_passing_not_pending(self, vote_bot):
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        await vote_bot.send_issue_digest("Issue", [], total=2, passing=1)
        text = vote_bot.application.bot.send_message.await_args.kwargs["text"]
        assert "1 of 2 links worth your time" in text

    @pytest.mark.asyncio
    async def test_newsletter_command_reports_unscored(self, vote_bot):
        vote_bot.newsletter_callback = AsyncMock(return_value={
            "entries": 3, "items": [], "below": [], "threshold": 50, "unscored": 3,
        })
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        update = MagicMock(); update.message.reply_text = AsyncMock()
        await vote_bot._process_newsletter(update, "https://news.example/issue")
        reply = update.message.reply_text.await_args_list[-1].args[0]
        assert "3 couldn't be scored" in reply
        assert "Nothing passed" not in reply

    def test_count_only_when_no_new_rejects(self, bot):
        msgs = bot._format_below_threshold([], 50, earlier=2)
        assert msgs == [("🔽 <i>2 below threshold (50), scored earlier, not repeated</i>", None)]

    @pytest.mark.asyncio
    async def test_send_count_only(self, vote_bot):
        await vote_bot.send_below_threshold([], 50, earlier=2)
        vote_bot.application.bot.send_message.assert_awaited_once()


class TestUnstar:
    @staticmethod
    def _run(bot, args):
        msg = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(message=msg)
        asyncio.run(bot._handle_unstar(update, SimpleNamespace(args=args)))
        return msg.reply_text.await_args.args[0]

    def test_unstars_each_and_says_who_was_not_starred(self):
        cb = AsyncMock(side_effect=[True, False])
        bot = TelegramCurator(bot_token="fake:token", chat_id="12345", unstar_author_callback=cb)

        text = self._run(bot, ["https://x.com/DanRobinson/status/1", "@nobody"])

        assert text == "☆ @danrobinson unstarred\n@nobody wasn't starred"
        assert [c.kwargs["username"] for c in cb.await_args_list] == ["danrobinson", "nobody"]

    def test_error_is_reported_per_author(self):
        cb = AsyncMock(side_effect=[RuntimeError("db down"), True])
        bot = TelegramCurator(bot_token="fake:token", chat_id="12345", unstar_author_callback=cb)

        assert self._run(bot, ["a", "b"]) == "❌ @a — error\n☆ @b unstarred"

    def test_usage_without_args(self):
        cb = AsyncMock()
        bot = TelegramCurator(bot_token="fake:token", chat_id="12345", unstar_author_callback=cb)

        assert self._run(bot, []).startswith("Usage: /unstar")
        cb.assert_not_awaited()

    def test_authorless_url_is_reported_and_batch_continues(self):
        cb = AsyncMock(return_value=True)
        bot = TelegramCurator(bot_token="fake:token", chat_id="12345", unstar_author_callback=cb)

        text = self._run(bot, ["https://x.com/i/status/123", "bob"])

        assert text.splitlines()[0].startswith("❌ https://x.com/i/status/123 isn't a username")
        assert text.splitlines()[1] == "☆ @bob unstarred"
        assert [c.kwargs["username"] for c in cb.await_args_list] == ["bob"]


class TestStarRejectsNonHandles:
    def test_authorless_url_is_not_starred(self):
        cb = AsyncMock(return_value="favorited")
        bot = TelegramCurator(bot_token="fake:token", chat_id="12345", favorite_author_callback=cb)
        msg = SimpleNamespace(reply_text=AsyncMock())

        asyncio.run(bot._star_authors(SimpleNamespace(message=msg), ["https://x.com/i/status/1", "alice"]))

        lines = msg.reply_text.await_args.args[0].splitlines()
        assert lines[0].startswith("❌ https://x.com/i/status/1 isn't a username")
        assert lines[1] == "⭐ @alice starred"
        assert [c.kwargs["username"] for c in cb.await_args_list] == ["alice"]


class TestListedItemButton:
    STORED = {
        "item_id": "blog_1", "content_type": "blog_post", "title": "Routers & price",
        "text": "Routers & price\n\nBenchmarks three aggregators.", "url": "https://e.com/p",
        "author_username": "e.com", "author_name": "Mrrobot", "metrics": {}, "raw_data": {},
        "sent_to_telegram": None, "telegram_message_id": None, "telegram_chat_id": None,
    }

    def _tap(self, bot):
        update, query = _query("item:blog_1")
        return bot._handle_feedback(update, MagicMock()), query

    def test_callback_data_fits_telegram_limit(self, bot):
        item = {**self.STORED, "item_id": "blog_" + "f" * 16, "filter_score": 30}
        _, kb = bot._format_below_threshold([item], 50)[0]
        assert len(kb.inline_keyboard[0][0].callback_data.encode()) <= 64

    @pytest.mark.asyncio
    async def test_tap_sends_item_with_vote_keyboard(self, vote_bot):
        vote_bot.like_tweet_callback = AsyncMock(return_value=dict(self.STORED))
        vote_bot.mark_sent_callback = AsyncMock()
        tap, query = self._tap(vote_bot)
        await tap
        kwargs = vote_bot.application.bot.send_message.call_args[1]
        assert "<b>Routers &amp; price</b>\n\nBenchmarks three aggregators." in kwargs["text"]
        rows = kwargs["reply_markup"].inline_keyboard
        assert rows[0][1].callback_data == "vote:blog_1:up:1"
        vote_bot.mark_sent_callback.assert_awaited_once_with("blog_1", 555, replacement=True)
        vote_bot.feedback_callback.assert_not_awaited()  # opening is not a vote
        query.edit_message_reply_markup.assert_not_awaited()  # the list keeps its buttons

    @pytest.mark.asyncio
    async def test_second_tap_points_at_the_message(self, vote_bot):
        vote_bot.like_tweet_callback = AsyncMock(return_value=dict(self.STORED))
        tap, _ = self._tap(vote_bot)
        await tap
        vote_bot.application.bot.send_message.return_value = SimpleNamespace(message_id=556)
        tap, _ = self._tap(vote_bot)
        await tap
        assert vote_bot.application.bot.send_message.call_args[1]["reply_to_message_id"] == 555
        vote_bot.like_tweet_callback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_item_says_so(self, vote_bot):
        vote_bot.like_tweet_callback = AsyncMock(return_value=None)
        tap, _ = self._tap(vote_bot)
        await tap
        assert "no longer stored" in vote_bot.application.bot.send_message.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_undo_after_restart_keeps_author_row(self, vote_bot):
        vote_bot.lookup_message_callback = AsyncMock(return_value=dict(self.STORED))
        update, query = _query("vote:blog_1:up:1")
        await vote_bot._handle_feedback(update, MagicMock())
        update, query = _query("undo:blog_1")
        await vote_bot._handle_feedback(update, MagicMock())
        await _settle(vote_bot)
        rows = query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard
        assert [b.callback_data for b in rows[1]] == ["fav:e.com:blog_1", "mute:e.com:blog_1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("author", ["a-very-long-subdomain.of-some-blog.example.com", "e.com:8443"])
    async def test_awkward_author_is_resolved_from_the_row(self, vote_bot, author):
        item_id = "blog_" + "f" * 16
        rows = vote_bot._make_tweet_buttons(item_id, author).inline_keyboard
        data = [b.callback_data for b in rows[1]]
        assert data == [f"fav::{item_id}", f"mute::{item_id}"]
        row = {**self.STORED, "item_id": item_id, "author_username": author}
        vote_bot.lookup_message_callback = AsyncMock(return_value=row)  # as after a restart
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        vote_bot.mute_author_callback = AsyncMock(return_value="muted")
        for d in data:
            update, _ = _query(d)
            await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.favorite_author_callback.assert_awaited_once_with(username=author)
        vote_bot.mute_author_callback.assert_awaited_once_with(username=author)

    @pytest.mark.asyncio
    async def test_unknown_author_is_reported_not_toggled(self, vote_bot):
        vote_bot.favorite_author_callback = AsyncMock()
        update, _ = _query("fav::blog_1")
        await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.favorite_author_callback.assert_not_awaited()
        assert "author" in vote_bot.application.bot.send_message.call_args[1]["text"]

    def test_at_most_100_buttons_per_message(self, bot):
        items = [
            {"item_id": f"b{n}", "filter_score": 1, "title": "T", "url": "https://e.com/" + "x" * 2000}
            for n in range(120)
        ]
        msgs = bot._format_below_threshold(items, 50)
        assert [sum(len(r) for r in kb.inline_keyboard) for _, kb in msgs] == [100, 20]

    @pytest.mark.parametrize("change, expected", [
        ({"author_name": None}, "<b>e.com</b>"),
        ({"title": "AI", "text": "AIs are coming"}, "AIs are coming"),
        ({"title": None, "text": "w " * 100 + "the end"}, "the end"),
    ])
    def test_stored_row_formatting(self, bot, change, expected):
        assert expected in bot._format_item_message({**self.STORED, **change})


class TestCaptureKnownItem:
    """A pasted URL (or tracking link) of an item that is already in the chat."""

    ROW = {
        **TestListedItemButton.STORED, "telegram_message_id": 77, "telegram_chat_id": 12345,
        "sent_to_telegram": "2026-12-05T01:00:00+00:00",
    }

    async def _paste(self, bot, row):
        bot.capture_url_callback = AsyncMock(return_value=dict(row))
        bot.mark_sent_callback = AsyncMock()
        update = MagicMock()
        update.message.reply_text = AsyncMock(return_value=AsyncMock())
        await bot._capture_url(update, "https://bot.example/r/blog_1", reason="why")
        return bot.application.bot

    @pytest.mark.asyncio
    async def test_votes_on_the_existing_card(self, vote_bot):
        api = await self._paste(vote_bot, self.ROW)
        api.send_message.assert_awaited_once()
        assert api.send_message.call_args[1]["reply_to_message_id"] == 77
        assert vote_bot._pending_feedback["blog_1"]["message_id"] == 77
        vote_bot.mark_sent_callback.assert_not_awaited()  # mapping and delivery time untouched
        vote_bot._pending_feedback["blog_1"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_card_gone_sends_a_replacement(self, vote_bot):
        import telegram.error
        vote_bot.application.bot.send_message = AsyncMock(side_effect=[
            telegram.error.BadRequest("Message to be replied not found"),
            SimpleNamespace(message_id=555),
        ])
        await self._paste(vote_bot, self.ROW)
        vote_bot.mark_sent_callback.assert_awaited_once_with("blog_1", 555, replacement=True)
        vote_bot._pending_feedback["blog_1"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_card_in_another_chat_is_ignored(self, vote_bot):
        api = await self._paste(vote_bot, {**self.ROW, "telegram_chat_id": 999})
        assert "reply_to_message_id" not in api.send_message.call_args[1]
        assert vote_bot._pending_feedback["blog_1"]["message_id"] == 555
        vote_bot._pending_feedback["blog_1"]["task"].cancel()

    @pytest.mark.asyncio
    async def test_replacing_a_hand_opened_card_keeps_delivery_time_null(self, vote_bot):
        import telegram.error
        vote_bot.application.bot.send_message = AsyncMock(side_effect=[
            telegram.error.BadRequest("Message to be replied not found"),
            SimpleNamespace(message_id=555),
        ])
        await self._paste(vote_bot, {**self.ROW, "sent_to_telegram": None})
        vote_bot.mark_sent_callback.assert_awaited_once_with("blog_1", 555, replacement=True)
        vote_bot._pending_feedback["blog_1"]["task"].cancel()

    async def _paste_then_undo(self, bot, saved_row):
        bot.latest_vote_callback = AsyncMock(return_value=saved_row)
        bot.lookup_message_callback = AsyncMock(return_value=dict(self.ROW))
        await self._paste(bot, self.ROW)
        update, query = _query("undo:blog_1", message_id=77)
        await bot._handle_feedback(update, MagicMock())
        await _settle(bot)
        bot.feedback_callback.assert_not_awaited()
        return query.edit_message_reply_markup.call_args[1]["reply_markup"].inline_keyboard

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["button", "reaction"])
    async def test_undo_goes_back_to_the_saved_vote(self, vote_bot, source):
        rows = await self._paste_then_undo(vote_bot, {
            "value": "down", "strength": 1, "source": source, "telegram_message_id": 77,
        })
        assert [b.callback_data for row in rows for b in row] == ["voted"]
        assert vote_bot._item_votes["blog_1"].vote == "down"
        assert vote_bot._vote_origins["blog_1"] == (source, 77)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved", [
        None, {"value": "skip", "strength": 1, "source": "meh", "telegram_message_id": 77},
    ])
    async def test_undo_without_an_explicit_vote_restores_buttons(self, vote_bot, saved):
        rows = await self._paste_then_undo(vote_bot, saved)
        assert rows[0][1].callback_data == "vote:blog_1:up:1"
        assert "blog_1" not in vote_bot._item_votes

    @pytest.mark.asyncio
    async def test_author_looked_up_even_when_links_are_known(self, vote_bot):
        vote_bot._remember_links({"item_id": "blog_1", "author_username": None})
        vote_bot.lookup_message_callback = AsyncMock(
            return_value={**self.ROW, "author_username": "e.com:8443"})
        vote_bot.favorite_author_callback = AsyncMock(return_value="favorited")
        update, _ = _query("fav::blog_1", message_id=77)
        await vote_bot._handle_feedback(update, MagicMock())
        vote_bot.favorite_author_callback.assert_awaited_once_with(username="e.com:8443")


class TestEssayIssues:
    ESSAY = {"item_id": "blog_" + "e" * 16, "filter_score": 30}

    @pytest.mark.asyncio
    async def test_essay_header_offers_its_links(self, vote_bot):
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        await vote_bot.send_issue_digest("Charts", [], total=8, passing=0, essay=self.ESSAY)
        kwargs = vote_bot.application.bot.send_message.await_args.kwargs
        assert "Read as an essay" in kwargs["text"] and "below the threshold" in kwargs["text"]
        [[button]] = kwargs["reply_markup"].inline_keyboard
        assert "Score its 8 links" in button.text
        assert button.callback_data == f"nl_links:{self.ESSAY['item_id']}"
        assert len(button.callback_data.encode()) <= 64

    @pytest.mark.asyncio
    async def test_essay_without_links_has_no_button(self, vote_bot):
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        await vote_bot.send_issue_digest("Charts", [self.ESSAY], total=0, passing=1, essay=self.ESSAY)
        kwargs = vote_bot.application.bot.send_message.await_args.kwargs
        assert "it passed" in kwargs["text"] and kwargs["reply_markup"] is None

    @pytest.mark.asyncio
    async def test_digest_header_has_no_button(self, vote_bot):
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        await vote_bot.send_issue_digest("Issue", [], total=2, passing=1)
        assert vote_bot.application.bot.send_message.await_args.kwargs["reply_markup"] is None

    @pytest.mark.asyncio
    async def test_newsletter_command_essay_reply(self, vote_bot):
        vote_bot.newsletter_callback = AsyncMock(return_value={
            "entries": 3, "items": [], "below": [self.ESSAY], "threshold": 50,
            "essay_id": self.ESSAY["item_id"],
        })
        vote_bot._send_scored_items = AsyncMock(return_value=[])
        vote_bot.send_below_threshold = AsyncMock()
        update = MagicMock(); update.message.reply_text = AsyncMock()
        await vote_bot._process_newsletter(update, "https://www.a16z.news/p/charts")
        call = update.message.reply_text.await_args_list[-1]
        assert "Read as an essay" in call.args[0]
        assert call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.startswith("nl_links:")
        vote_bot.send_below_threshold.assert_awaited_once_with([self.ESSAY], 50)

    @pytest.mark.asyncio
    async def test_button_scores_links_and_removes_itself(self, vote_bot):
        good = {"item_id": "blog_g", "filter_score": 80}
        low = {"item_id": "blog_l", "filter_score": 20}
        vote_bot.essay_links_callback = AsyncMock(return_value={
            "entries": 2, "items": [good], "below": [low], "threshold": 50, "unscored": 0,
        })
        vote_bot._send_scored_items = AsyncMock(return_value=[(good, 900)])
        vote_bot.send_below_threshold = AsyncMock()
        update, query = _query(f"nl_links:{self.ESSAY['item_id']}")

        await vote_bot._handle_feedback(update, MagicMock())

        vote_bot.essay_links_callback.assert_awaited_once_with(self.ESSAY["item_id"])
        query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        assert "Found 2 links; 1 worth your time." in query.message.reply_text.await_args.args[0]
        vote_bot._send_scored_items.assert_awaited_once_with([good])
        vote_bot.send_below_threshold.assert_awaited_once_with([low], 50)
        assert not vote_bot._essay_links_running

    @pytest.mark.asyncio
    async def test_button_failure_restores_it(self, vote_bot):
        vote_bot.essay_links_callback = AsyncMock(side_effect=RuntimeError("db down"))
        update, query = _query(f"nl_links:{self.ESSAY['item_id']}")
        keyboard = object()
        query.message.reply_markup = keyboard

        await vote_bot._handle_feedback(update, MagicMock())

        assert [c.kwargs["reply_markup"] for c in query.edit_message_reply_markup.await_args_list] == [None, keyboard]
        assert "Couldn't score its links" in query.message.reply_text.await_args.args[0]
        assert not vote_bot._essay_links_running

    @pytest.mark.asyncio
    async def test_second_tap_while_running_is_ignored(self, vote_bot):
        release = asyncio.Event()

        async def slow(_):
            await release.wait()
            return None
        vote_bot.essay_links_callback = AsyncMock(side_effect=slow)
        first = asyncio.create_task(vote_bot._handle_feedback(_query(f"nl_links:{self.ESSAY['item_id']}")[0], MagicMock()))
        await asyncio.sleep(0)
        await vote_bot._handle_feedback(_query(f"nl_links:{self.ESSAY['item_id']}")[0], MagicMock())
        release.set()
        await first
        vote_bot.essay_links_callback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_nothing_left(self, vote_bot):
        vote_bot.essay_links_callback = AsyncMock(return_value={"entries": 0, "items": [], "below": []})
        update, query = _query(f"nl_links:{self.ESSAY['item_id']}")
        await vote_bot._handle_feedback(update, MagicMock())
        assert "No links left" in query.message.reply_text.await_args.args[0]
        query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)

    @pytest.mark.asyncio
    async def test_missing_essay(self, vote_bot):
        vote_bot.essay_links_callback = AsyncMock(return_value=None)
        update, query = _query(f"nl_links:{self.ESSAY['item_id']}")
        await vote_bot._handle_feedback(update, MagicMock())
        assert "no longer stored" in query.message.reply_text.await_args.args[0]

    async def _incomplete(self, vote_bot, result, sent):
        vote_bot.essay_links_callback = AsyncMock(return_value=result)
        vote_bot._send_scored_items = AsyncMock(return_value=sent)
        vote_bot.send_below_threshold = AsyncMock(return_value=True)
        update, query = _query(f"nl_links:{self.ESSAY['item_id']}")
        keyboard = object()
        query.message.reply_markup = keyboard
        await vote_bot._handle_feedback(update, MagicMock())
        return query, keyboard

    @pytest.mark.asyncio
    async def test_unscored_links_bring_the_button_back(self, vote_bot):
        query, keyboard = await self._incomplete(vote_bot, {
            "entries": 3, "items": [], "below": [], "threshold": 50, "unscored": 3,
        }, [])
        assert query.edit_message_reply_markup.await_args.kwargs["reply_markup"] is keyboard
        assert "tap the button again" in query.message.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    async def test_undelivered_item_brings_the_button_back(self, vote_bot):
        good = {"item_id": "blog_g", "filter_score": 80}
        query, keyboard = await self._incomplete(vote_bot, {
            "entries": 1, "items": [good], "below": [], "threshold": 50, "unscored": 0,
        }, [])
        assert query.edit_message_reply_markup.await_args.kwargs["reply_markup"] is keyboard

    @pytest.mark.asyncio
    async def test_failed_list_brings_the_button_back(self, vote_bot):
        low = {"item_id": "blog_l", "filter_score": 20, "title": "Low", "url": "https://e.com/l"}
        vote_bot.essay_links_callback = AsyncMock(return_value={
            "entries": 1, "items": [], "below": [low], "threshold": 50, "unscored": 0,
        })
        vote_bot.application.bot.send_message = AsyncMock(side_effect=RuntimeError("flood"))
        update, query = _query(f"nl_links:{self.ESSAY['item_id']}")
        keyboard = object()
        query.message.reply_markup = keyboard
        await vote_bot._handle_feedback(update, MagicMock())
        assert query.edit_message_reply_markup.await_args.kwargs["reply_markup"] is keyboard

    @pytest.mark.asyncio
    async def test_header_reports_failure(self, vote_bot):
        vote_bot.application.bot.send_message = AsyncMock(side_effect=RuntimeError("flood"))
        assert await vote_bot.send_issue_header("Charts", 8, passing=0, essay=self.ESSAY) is False


class TestBelowThresholdWithoutTelegram:
    @pytest.mark.asyncio
    async def test_reports_failure_when_links_cannot_be_sent(self, bot):
        bot.application = None
        assert await bot.send_below_threshold([{"item_id": "a", "filter_score": 10}], 50) is False
        assert await bot.send_below_threshold([], 50, earlier=2) is True  # count only
        assert await bot.send_below_threshold([], 50) is True
