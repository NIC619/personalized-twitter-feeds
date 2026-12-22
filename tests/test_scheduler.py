"""Tests for DailyCurator and feedback_handler."""

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from src.scheduler import DailyCurator, feedback_handler


@pytest.fixture
def components():
    """Create mocked component dependencies."""
    twitter = MagicMock()
    claude = MagicMock()
    telegram = AsyncMock()
    telegram.chat_id = "12345"
    db = MagicMock()
    db.get_scored_ids.return_value = set()
    db.get_latest_profiles.return_value = {}
    return twitter, claude, telegram, db


@pytest.fixture
def mock_embedding_manager():
    """Mocked EmbeddingManager."""
    mgr = MagicMock()
    mgr.enabled = True
    mgr.find_neighbors.return_value = {}
    mgr.generate_embedding.return_value = [0.1] * 1536
    return mgr


@pytest.fixture
def curator(components):
    """DailyCurator with all mocked dependencies."""
    twitter, claude, telegram, db = components
    return DailyCurator(
        twitter=twitter,
        claude=claude,
        telegram=telegram,
        db=db,
        filter_threshold=70,
        favorite_threshold_offset=20,
        muted_threshold_offset=15,
    )


# --- _deduplicate_tweets ---

class TestDeduplicateTweets:
    def test_skip_already_scored(self, curator):
        curator.db.get_scored_ids.return_value = {"1"}
        assert curator._deduplicate_tweets([{"item_id": "1", "text": "old"}]) == []

    def test_keep_new_tweet(self, curator):
        curator.db.get_scored_ids.return_value = set()
        result = curator._deduplicate_tweets([{"item_id": "1", "text": "new"}])
        assert [t["item_id"] for t in result] == ["1"]

    @pytest.mark.asyncio
    async def test_starred_direct_copy_beats_home_timeline_retweet(self, curator):
        via_rt = {"item_id": "1", "author_username": "fav", "text": "x", "is_retweet": True,
                  "retweeted_by": {"author_username": "someone"}}
        direct = {"item_id": "1", "author_username": "fav", "text": "x", "is_retweet": False}
        curator.twitter.fetch_timeline.return_value = [via_rt]
        curator.twitter.fetch_user_tweets.return_value = [direct]
        curator.db.get_favorite_authors.return_value = ["fav"]
        curator.db.get_muted_authors.return_value = []
        curator.claude.filter_tweets.return_value = []

        stats = await curator.run_daily_curation()

        sent = curator.claude.filter_tweets.call_args[0][0]
        assert len(sent) == 1 and sent[0] is direct
        assert stats["starred_new"] == 0  # same id was already in the home timeline

    def test_same_original_direct_and_via_retweet_keeps_direct(self, curator):
        curator.db.get_scored_ids.return_value = set()
        via_rt = {"item_id": "1", "text": "x", "is_retweet": True, "retweeted_by": {"author_username": "s"}}
        direct = {"item_id": "1", "text": "x", "is_retweet": False}
        for order in ([via_rt, direct], [direct, via_rt]):
            result = curator._deduplicate_tweets(order)
            assert len(result) == 1 and result[0] is direct

    def test_mixed_new_and_old_single_query(self, curator):
        curator.db.get_scored_ids.return_value = {"old"}
        tweets = [
            {"item_id": "old", "text": "already scored"},
            {"item_id": "new", "text": "fresh"},
        ]
        result = curator._deduplicate_tweets(tweets)
        assert [t["item_id"] for t in result] == ["new"]
        curator.db.get_scored_ids.assert_called_once_with(["old", "new"])

    def test_empty(self, curator):
        assert curator._deduplicate_tweets([]) == []
        curator.db.get_scored_ids.assert_not_called()


# --- run_daily_curation ---

class TestRunDailyCuration:
    @pytest.mark.asyncio
    async def test_empty_timeline(self, curator):
        curator.twitter.fetch_timeline.return_value = []
        curator.db.get_favorite_authors.return_value = []

        stats = await curator.run_daily_curation()

        assert stats["fetched"] == 0

    @pytest.mark.asyncio
    async def test_missing_quotes_filled_only_for_what_is_scored(self, curator):
        tweets = [
            {"item_id": "1", "author_username": "a", "text": "new", "is_retweet": True},
            {"item_id": "2", "author_username": "a", "text": "old", "is_retweet": False},
            {"item_id": "3", "author_username": "a", "text": "spam word", "is_retweet": False},
        ]
        curator.twitter.fetch_timeline.return_value = tweets
        curator.twitter.fetch_user_tweets.return_value = []
        curator.db.get_favorite_authors.return_value = []
        curator.db.get_muted_authors.return_value = []
        curator.db.get_blocked_keywords.return_value = ["spam"]
        curator._deduplicate_tweets = lambda ts: [t for t in ts if t["item_id"] != "2"]
        curator.claude.filter_tweets.return_value = []
        await curator.run_daily_curation()
        [batch] = curator.twitter.fill_missing_quotes.call_args[0]
        assert [t["item_id"] for t in batch] == ["1"]

    @pytest.mark.asyncio
    async def test_full_workflow_with_author_tiers(self, curator):
        tweets = [
            {"item_id": "1", "author_username": "fav_author", "text": "a", "is_retweet": False},
            {"item_id": "2", "author_username": "normal_author", "text": "b", "is_retweet": False},
            {"item_id": "3", "author_username": "muted_author", "text": "c", "is_retweet": False},
        ]
        curator.twitter.fetch_timeline.return_value = tweets
        curator.twitter.fetch_user_tweets.return_value = []
        curator.db.get_favorite_authors.return_value = ["fav_author"]
        curator.db.get_muted_authors.return_value = ["muted_author"]

        # Claude scores all at 60 — below default 70 but above favorite 50
        scored_tweets = []
        for t in tweets:
            t_copy = dict(t)
            t_copy["filter_score"] = 60
            t_copy["filter_reason"] = "moderate"
            t_copy["filtered"] = True
            scored_tweets.append(t_copy)
        curator.claude.filter_tweets.return_value = scored_tweets

        # send_daily_digest returns list of (tweet, message_id) tuples
        async def mock_digest(groups, **kw):
            return [(t, 101 + i) for i, g in enumerate(groups) for t in g]
        curator.telegram.send_daily_digest.side_effect = mock_digest

        stats = await curator.run_daily_curation()

        # fav_author threshold = 50 → 60 passes
        # normal_author threshold = 70 → 60 fails
        # muted_author threshold = 85 → 60 fails
        assert stats["filtered"] == 1

    @pytest.mark.asyncio
    async def test_retweets_are_scored_like_any_tweet(self, curator):
        # Retweets are stored as the original tweet and are no longer filtered
        # by who retweeted them; they all reach the scorer.
        tweets = [
            {"item_id": "1", "author_username": "orig_a", "text": "something", "is_retweet": True,
             "retweeted_by": {"author_username": "normal"}},
            {"item_id": "2", "author_username": "orig_b", "text": "something else", "is_retweet": True,
             "retweeted_by": {"author_username": "Fav"}},
            {"item_id": "3", "author_username": "normal", "text": "original", "is_retweet": False},
        ]
        curator.twitter.fetch_timeline.return_value = tweets
        curator.twitter.fetch_user_tweets.return_value = []
        curator.db.get_favorite_authors.return_value = ["fav"]
        curator.db.get_muted_authors.return_value = []

        scored = []
        for t in tweets:
            t_copy = dict(t)
            t_copy["filter_score"] = 80
            t_copy["filter_reason"] = "good"
            t_copy["filtered"] = True
            scored.append(t_copy)
        curator.claude.filter_tweets.return_value = scored

        async def mock_digest(groups, **kw):
            return [(t, 201 + i) for i, g in enumerate(groups) for t in g]
        curator.telegram.send_daily_digest.side_effect = mock_digest

        stats = await curator.run_daily_curation()

        assert stats["retweets"] == 2
        assert "skipped_retweets" not in stats
        call_args = curator.claude.filter_tweets.call_args
        assert len(call_args[0][0]) == 3

    @pytest.mark.asyncio
    async def test_all_duplicates(self, curator):
        tweets = [{"item_id": "1", "author_username": "a", "text": "x", "is_retweet": False}]
        curator.twitter.fetch_timeline.return_value = tweets
        curator.twitter.fetch_user_tweets.return_value = []
        curator.db.get_favorite_authors.return_value = []
        curator.db.get_scored_ids.return_value = {"1"}

        stats = await curator.run_daily_curation()

        assert stats["new"] == 0
        curator.claude.filter_tweets.assert_not_called()


# --- feedback_handler ---

class TestFeedbackHandler:
    @pytest.mark.asyncio
    async def test_returns_inserted_row_id(self):
        db = MagicMock()
        db.save_signal.return_value = {"id": 77}
        assert await feedback_handler(
            db=db, item_id="1", vote="up", telegram_message_id=7,
        ) == 77

    @pytest.mark.asyncio
    async def test_writes_vote_signal(self):
        db = MagicMock()

        await feedback_handler(
            db=db, item_id="123", vote="up", telegram_message_id=42, notes="great content",
        )

        db.save_signal.assert_called_once_with(
            item_id="123", kind="vote", value="up", strength=1,
            reason="great content", source="button", telegram_message_id=42,
        )

    @pytest.mark.asyncio
    async def test_strength_and_source_passed_to_signal(self):
        db = MagicMock()
        await feedback_handler(
            db=db, item_id="1", vote="up", telegram_message_id=7,
            strength=2, source="reaction",
        )
        kwargs = db.save_signal.call_args[1]
        assert kwargs["strength"] == 2 and kwargs["source"] == "reaction"

    @pytest.mark.asyncio
    async def test_insert_error_raises_and_skips_embedding(self, mock_embedding_manager):
        db = MagicMock()
        db.save_signal.side_effect = Exception("DB error")

        with pytest.raises(Exception, match="DB error"):
            await feedback_handler(
                db=db, item_id="123", vote="up", telegram_message_id=42,
                embedding_manager=mock_embedding_manager,
            )
        # No embedding attempted when the vote itself failed
        mock_embedding_manager.generate_embedding.assert_not_called()

    @pytest.mark.asyncio
    async def test_replace_deletes_old_reaction_only_after_insert(self):
        db = MagicMock()
        db.save_signal.return_value = {"id": 6}
        await feedback_handler(db=db, item_id="1", vote="down", telegram_message_id=7, replace=True)
        calls = [c[0] for c in db.method_calls]
        assert calls == ["save_signal", "delete_replaced_reaction"]
        db.delete_replaced_reaction.assert_called_once_with("1", 7, 6)

    @pytest.mark.asyncio
    async def test_replace_keeps_previous_vote_when_insert_fails(self):
        db = MagicMock()
        db.save_signal.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            await feedback_handler(db=db, item_id="1", vote="down", telegram_message_id=7, replace=True)
        db.delete_replaced_reaction.assert_not_called()

    @pytest.mark.asyncio
    async def test_embeds_item_on_feedback(self, mock_embedding_manager):
        db = MagicMock()
        db.has_embedding.return_value = False
        db.get_item.return_value = {"item_id": "123", "text": "great content"}

        await feedback_handler(
            db=db, item_id="123", vote="up", telegram_message_id=42,
            embedding_manager=mock_embedding_manager,
        )

        db.save_signal.assert_called_once()
        mock_embedding_manager.generate_embedding.assert_called_once_with("great content")
        db.save_embedding.assert_called_once_with("123", [0.1] * 1536)

    @pytest.mark.asyncio
    async def test_skips_embedding_if_already_exists(self, mock_embedding_manager):
        db = MagicMock()
        db.has_embedding.return_value = True

        await feedback_handler(
            db=db, item_id="123", vote="up", telegram_message_id=42,
            embedding_manager=mock_embedding_manager,
        )

        mock_embedding_manager.generate_embedding.assert_not_called()
        db.save_embedding.assert_not_called()

    @pytest.mark.asyncio
    async def test_embedding_failure_does_not_block_feedback(self, mock_embedding_manager):
        db = MagicMock()
        db.has_embedding.side_effect = Exception("DB error")

        await feedback_handler(
            db=db, item_id="123", vote="up", telegram_message_id=42,
            embedding_manager=mock_embedding_manager,
        )

        db.save_signal.assert_called_once()


class TestPickExploration:
    def _curator(self, components, n):
        twitter, claude, telegram, db = components
        return DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db,
            filter_threshold=70, favorite_threshold_offset=20,
            muted_threshold_offset=15, exploration_per_run=n,
        )

    def test_picks_only_scored_non_passed(self, components):
        curator = self._curator(components, 5)
        scored = [
            {"item_id": "pass", "filter_score": 90, "filter_reason": "x"},
            {"item_id": "low", "filter_score": 30, "filter_reason": "x"},
            {"item_id": "unscored", "filter_score": 0, "filter_reason": "Not scored by Claude"},
            {"item_id": "none"},
        ]
        picked = curator._pick_exploration(scored, [scored[0]])
        assert [t["item_id"] for t in picked] == ["low"]

    def test_respects_limit(self, components):
        curator = self._curator(components, 2)
        scored = [{"item_id": str(i), "filter_score": 10, "filter_reason": "x"} for i in range(10)]
        assert len(curator._pick_exploration(scored, [])) == 2

    def test_disabled(self, components):
        curator = self._curator(components, 0)
        scored = [{"item_id": "1", "filter_score": 10, "filter_reason": "x"}]
        assert curator._pick_exploration(scored, []) == []

    @pytest.mark.asyncio
    async def test_exploration_items_sent_and_flagged(self, components):
        twitter, claude, telegram, db = components
        curator = self._curator(components, 1)
        tweets = [
            {"item_id": "1", "author_username": "dev", "text": "good", "is_retweet": False},
            {"item_id": "2", "author_username": "dev", "text": "meh", "is_retweet": False},
        ]
        twitter.fetch_timeline.return_value = tweets
        twitter.fetch_user_tweets.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []

        def fake_filter(items, threshold, **kw):
            items[0].update(filter_score=90, filter_reason="great", filtered=True)
            items[1].update(filter_score=20, filter_reason="meh", filtered=False)
            return [items[0]]
        claude.filter_tweets.side_effect = fake_filter

        async def mock_digest(groups, **kw):
            return [(t, 101 + i) for i, g in enumerate(groups) for t in g]
        telegram.send_daily_digest.side_effect = mock_digest

        stats = await curator.run_daily_curation()

        assert stats["exploration"] == 1
        assert stats["filtered"] == 2
        sent = [t for g in telegram.send_daily_digest.call_args[0][0] for t in g]
        flagged = [t for t in sent if t.get("exploration")]
        assert [t["item_id"] for t in flagged] == ["2"]
        saved = db.save_items.call_args[0][0]
        assert any(t.get("exploration") for t in saved if t["item_id"] == "2")


class TestRagInPipeline:
    @pytest.mark.asyncio
    async def test_neighbors_passed_to_claude(self, components, mock_embedding_manager):
        twitter, claude, telegram, db = components

        curator = DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db,
            filter_threshold=70, favorite_threshold_offset=20,
            muted_threshold_offset=15, embedding_manager=mock_embedding_manager,
            neighbors_per_item=4,
        )

        tweets = [
            {"item_id": "1", "author_username": "dev", "text": "rollup stuff", "is_retweet": False},
        ]
        twitter.fetch_timeline.return_value = tweets
        twitter.fetch_user_tweets.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []

        mock_embedding_manager.find_neighbors.return_value = {
            "1": [{"item_id": "x", "text": "liked tweet", "author_username": "a", "vote": "up", "similarity": 0.9}],
        }

        scored = [dict(tweets[0], filter_score=80, filter_reason="good", filtered=True)]
        claude.filter_tweets.return_value = scored
        async def mock_digest(groups, **kw):
            return [(t, 101 + i) for i, g in enumerate(groups) for t in g]
        telegram.send_daily_digest.side_effect = mock_digest

        stats = await curator.run_daily_curation()

        mock_embedding_manager.find_neighbors.assert_called_once_with(tweets, k=4)
        call_args = claude.filter_tweets.call_args
        assert call_args[1]["neighbors"] == mock_embedding_manager.find_neighbors.return_value
        assert stats.get("rag_items_with_neighbors") == 1

    @pytest.mark.asyncio
    async def test_neighbor_failure_is_non_fatal(self, components, mock_embedding_manager):
        twitter, claude, telegram, db = components
        curator = DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db,
            filter_threshold=70, favorite_threshold_offset=20,
            muted_threshold_offset=15, embedding_manager=mock_embedding_manager,
        )
        tweets = [{"item_id": "1", "author_username": "dev", "text": "x", "is_retweet": False}]
        twitter.fetch_timeline.return_value = tweets
        twitter.fetch_user_tweets.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []
        mock_embedding_manager.find_neighbors.side_effect = RuntimeError("pgvector down")
        claude.filter_tweets.return_value = []

        stats = await curator.run_daily_curation()

        assert stats["errors"] == []
        assert claude.filter_tweets.call_args[1]["neighbors"] is None

    @pytest.mark.asyncio
    async def test_pipeline_works_without_embedding_manager(self, components):
        twitter, claude, telegram, db = components

        curator = DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db,
            filter_threshold=70, favorite_threshold_offset=20,
            muted_threshold_offset=15,
        )

        tweets = [
            {"item_id": "1", "author_username": "dev", "text": "stuff", "is_retweet": False},
        ]
        twitter.fetch_timeline.return_value = tweets
        twitter.fetch_user_tweets.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []

        scored = [dict(tweets[0], filter_score=80, filter_reason="good", filtered=True)]
        claude.filter_tweets.return_value = scored
        async def mock_digest(groups, **kw):
            return [(t, 101 + i) for i, g in enumerate(groups) for t in g]
        telegram.send_daily_digest.side_effect = mock_digest

        stats = await curator.run_daily_curation()

        # Should work fine with no RAG
        call_args = claude.filter_tweets.call_args
        assert call_args[1].get("neighbors") is None


# --- feeds in the daily run ---

class TestFeedItems:
    def _curator(self, components, feed_fetcher):
        twitter, claude, telegram, db = components
        return DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db,
            filter_threshold=70, favorite_threshold_offset=20, muted_threshold_offset=15,
            feed_fetcher=feed_fetcher, feed_max_entries=5, exploration_per_run=0,
        )

    def test_no_fetcher(self, components):
        twitter, claude, telegram, db = components
        curator = DailyCurator(twitter=twitter, claude=claude, telegram=telegram, db=db)
        assert curator._fetch_feed_items() == []

    def test_only_unscored_entries_become_items(self, components):
        from src.blog_fetcher import BlogFetcher
        twitter, claude, telegram, db = components
        fetcher = MagicMock()
        fetcher.blog_fetcher.build_post = BlogFetcher.build_post
        fetcher.fetch_entries.return_value = [
            {"url": "https://x.example/new", "title": "New"},
            {"url": "https://x.example/old", "title": "Old"},
        ]
        old_id = BlogFetcher.build_post(url="https://x.example/old", title="Old")["item_id"]
        db.get_feeds.return_value = [{"url": "https://x.example/feed", "title": "X"}]
        db.get_scored_ids.return_value = {old_id}
        fetcher.entries_to_items.side_effect = lambda feed, entries, max_items: [
            {"item_id": "n", "url": e["url"]} for e in entries
        ]
        curator = self._curator(components, fetcher)

        items = curator._fetch_feed_items()

        assert [i["url"] for i in items] == ["https://x.example/new"]
        fetcher.entries_to_items.assert_called_once()
        assert fetcher.entries_to_items.call_args[1]["max_items"] == 5
        db.update_feed_state.assert_called_once_with("https://x.example/feed")

    def test_feed_error_recorded_and_non_fatal(self, components):
        twitter, claude, telegram, db = components
        fetcher = MagicMock()
        fetcher.fetch_entries.side_effect = RuntimeError("timeout")
        db.get_feeds.return_value = [{"url": "https://bad.example/feed"}]
        curator = self._curator(components, fetcher)

        assert curator._fetch_feed_items() == []
        db.update_feed_state.assert_called_once_with("https://bad.example/feed", error="timeout")

    @pytest.mark.asyncio
    async def test_feed_items_join_scoring_batch(self, components):
        twitter, claude, telegram, db = components
        tweets = [{"item_id": "1", "author_username": "dev", "text": "t", "is_retweet": False}]
        twitter.fetch_timeline.return_value = tweets
        twitter.fetch_user_tweets.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []
        fetcher = MagicMock()
        curator = self._curator(components, fetcher)
        curator._fetch_feed_items = MagicMock(return_value=[
            {"item_id": "blog_1", "author_username": "x.example", "text": "post", "is_retweet": False},
        ])
        claude.filter_tweets.return_value = []

        stats = await curator.run_daily_curation()

        scored_input = claude.filter_tweets.call_args[0][0]
        assert [i["item_id"] for i in scored_input] == ["1", "blog_1"]
        assert stats["feed_items"] == 1
        saved_ids = {i["item_id"] for i in db.save_items.call_args[0][0]}
        assert saved_ids == {"1", "blog_1"}

    @pytest.mark.asyncio
    async def test_feeds_processed_when_twitter_is_empty(self, components):
        twitter, claude, telegram, db = components
        twitter.fetch_timeline.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []
        db.get_blocked_keywords.return_value = []
        curator = self._curator(components, MagicMock())
        curator._fetch_feed_items = MagicMock(return_value=[
            {"item_id": "blog_1", "author_username": "x.example", "text": "post", "is_retweet": False},
        ])
        claude.filter_tweets.return_value = []

        stats = await curator.run_daily_curation()

        assert stats["feed_items"] == 1
        assert [i["item_id"] for i in claude.filter_tweets.call_args[0][0]] == ["blog_1"]

    @pytest.mark.asyncio
    async def test_feed_items_respect_keyword_blocklist(self, components):
        twitter, claude, telegram, db = components
        twitter.fetch_timeline.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []
        db.get_blocked_keywords.return_value = ["airdrop"]
        curator = self._curator(components, MagicMock())
        curator._fetch_feed_items = MagicMock(return_value=[
            {"item_id": "blog_1", "author_username": "x.example", "text": "Huge airdrop guide", "is_retweet": False},
            {"item_id": "blog_2", "author_username": "x.example", "text": "Consensus deep dive", "is_retweet": False},
        ])
        claude.filter_tweets.return_value = []

        stats = await curator.run_daily_curation()

        assert stats["skipped_blocked_keywords"] == 1
        assert [i["item_id"] for i in claude.filter_tweets.call_args[0][0]] == ["blog_2"]


# --- resend after a failed send ---

class TestResendUnsent:
    @pytest.mark.asyncio
    async def test_resends_and_marks(self, curator):
        items = [{"item_id": "1", "author_username": "a", "text": "t", "raw_data": {}},
                 {"item_id": "2", "author_username": "b", "text": "u", "raw_data": {}}]
        curator.db.get_unsent_filtered.return_value = items
        async def digest(groups, on_sent=None, **kw):
            await on_sent(items[0], 11)
            return [(items[0], 11), (items[1], None)]
        curator.telegram.send_daily_digest = AsyncMock(side_effect=digest)
        assert await curator.resend_unsent(hours=24) == 1
        curator.db.get_unsent_filtered.assert_called_once_with(hours=24)
        curator.db.mark_item_sent.assert_called_once_with("1", 11, 12345)

    @pytest.mark.asyncio
    async def test_nothing_to_resend(self, curator):
        curator.db.get_unsent_filtered.return_value = []
        assert await curator.resend_unsent() == 0
        curator.telegram.send_daily_digest.assert_not_awaited()


# --- newsletters by email ---

class TestInbox:
    def _curator(self, components, mailbox, newsletter):
        twitter, claude, telegram, db = components
        return DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db,
            filter_threshold=50, favorite_threshold_offset=20, muted_threshold_offset=15,
            newsletter=newsletter, mailbox=mailbox, email_max_per_run=5, exploration_per_run=0,
        )

    @pytest.mark.asyncio
    async def test_not_configured(self, components):
        curator = self._curator(components, None, None)
        assert await curator.process_inbox() == {"emails": 0, "entries": 0, "sent": 0}

    @staticmethod
    def _mailbox(uid="1", subject="Issue"):
        mailbox = MagicMock()
        mailbox.fetch_unseen.return_value = [{"uid": uid, "subject": subject, "sender": "a@b", "text": "..."}]
        return mailbox

    @staticmethod
    def _result(items, fresh, title="Issue", entries=None):
        return {
            "title": title, "entries": len(items) if entries is None else entries,
            "items": items, "fresh_ids": {i["item_id"] for i in fresh},
        }

    @pytest.mark.asyncio
    async def test_each_issue_sent_and_marked_seen(self, components):
        twitter, claude, telegram, db = components
        mailbox = MagicMock()
        mailbox.fetch_unseen.return_value = [
            {"uid": "7", "subject": "ETH Daily #7", "sender": "a@b", "text": "..."},
            {"uid": "8", "subject": "Broken", "sender": "a@b", "text": "..."},
        ]
        newsletter = MagicMock()
        good = {"item_id": "n1", "filter_score": 80, "author_username": "x.io"}
        bad = {"item_id": "n2", "filter_score": 20, "author_username": "x.io"}

        def from_email(mail):
            if mail["uid"] == "8":
                raise RuntimeError("extraction failed")
            return self._result([good, bad], [good, bad], title=mail["subject"])
        newsletter.from_email.side_effect = from_email
        async def issue(title, items, total, on_sent=None, passing=None, essay=None):
            await on_sent(good, 501)
            return [(good, 501)]
        telegram.send_issue_digest = AsyncMock(side_effect=issue)
        curator = self._curator(components, mailbox, newsletter)

        summary = await curator.process_inbox()

        assert summary == {"emails": 1, "entries": 2, "sent": 1}
        telegram.send_issue_digest.assert_awaited_once_with(
            "ETH Daily #7", [good], total=2, on_sent=curator._mark_sent, passing=1,
        )
        telegram.send_below_threshold.assert_awaited_once_with([bad], 50, earlier=0)
        mailbox.fetch_unseen.assert_called_once_with(5)
        mailbox.acknowledge.assert_called_once_with("7")  # the failed one stays unseen
        newsletter.forget_email.assert_called_once()  # only the acknowledged one
        assert newsletter.forget_email.call_args.args[0]["uid"] == "7"
        db.mark_item_sent.assert_called_once_with("n1", 501, 12345)

    @pytest.mark.asyncio
    async def test_delivery_failure_leaves_email_unseen_and_retries_only_unsent(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("9")
        a = {"item_id": "a", "filter_score": 90, "author_username": "x"}
        b = {"item_id": "b", "filter_score": 90, "author_username": "x"}
        low = {"item_id": "low", "filter_score": 20}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([a, b, low], [a, b, low])
        telegram.send_issue_digest = AsyncMock(return_value=[(a, 1)])  # b failed
        curator = self._curator(components, mailbox, newsletter)

        summary = await curator.process_inbox()
        assert summary["sent"] == 1
        mailbox.acknowledge.assert_not_called()
        telegram.send_below_threshold.assert_awaited_once_with([low], 50, earlier=0)

        # Next run: a is known as sent, only b goes out; the header still
        # counts both passing links; low was listed already, so only counted
        a_sent = {**a, "sent_to_telegram": "2026-10-31T00:00:00+00:00"}
        newsletter.from_email.return_value = self._result([a_sent, b, low], [])
        telegram.send_issue_digest = AsyncMock(return_value=[(b, 2)])
        telegram.send_below_threshold.reset_mock()
        await curator.process_inbox()
        telegram.send_issue_digest.assert_awaited_once_with(
            "Issue", [b], total=3, on_sent=curator._mark_sent, passing=2,
        )
        telegram.send_below_threshold.assert_awaited_once_with([], 50, earlier=1)
        mailbox.acknowledge.assert_called_once_with("9")

    @pytest.mark.asyncio
    async def test_unscored_retry_lists_each_link_once_even_if_extraction_differs(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("4")
        low = {"item_id": "low", "filter_score": 20}
        later = {"item_id": "later", "filter_score": None}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([low, later], [low, later])
        curator = self._curator(components, mailbox, newsletter)

        await curator.process_inbox()
        telegram.send_below_threshold.assert_awaited_once_with([low], 50, earlier=0)
        mailbox.acknowledge.assert_not_called()

        # Retry: extraction now misses `low`; `later` scores below threshold
        later_scored = {**later, "filter_score": 30}
        newsletter.from_email.return_value = self._result([later_scored], [later_scored], entries=2)
        telegram.send_below_threshold.reset_mock()
        telegram.send_issue_digest.reset_mock()
        await curator.process_inbox()
        telegram.send_issue_digest.assert_awaited_once_with(
            "Issue", [], total=1, on_sent=curator._mark_sent, passing=0,
        )
        telegram.send_below_threshold.assert_awaited_once_with([later_scored], 50, earlier=0)
        mailbox.acknowledge.assert_called_once_with("4")

    @pytest.mark.asyncio
    async def test_failed_acknowledgement_does_not_repeat_the_list(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("6")
        mailbox.acknowledge.side_effect = [OSError("imap down"), None]
        low = {"item_id": "low", "filter_score": 20}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([low], [low])
        curator = self._curator(components, mailbox, newsletter)

        await curator.process_inbox()  # logged; the run goes on
        telegram.send_below_threshold.assert_awaited_once()
        newsletter.forget_email.assert_not_called()  # its links stay remembered for the retry

        # Next run: everything is already scored, nothing new to send
        newsletter.from_email.return_value = self._result([low], [])
        telegram.send_below_threshold.reset_mock()
        telegram.send_issue_digest.reset_mock()
        await curator.process_inbox()
        telegram.send_issue_digest.assert_not_awaited()
        telegram.send_below_threshold.assert_not_awaited()
        assert mailbox.acknowledge.call_count == 2

    @pytest.mark.asyncio
    async def test_unscored_items_keep_email_unseen(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("4")
        a = {"item_id": "a", "filter_score": 90, "author_username": "x"}
        b = {"item_id": "b", "filter_score": None, "author_username": "x"}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([a, b], [a, b])
        telegram.send_issue_digest = AsyncMock(return_value=[(a, 1)])
        curator = self._curator(components, mailbox, newsletter)
        await curator.process_inbox()
        telegram.send_issue_digest.assert_awaited_once()  # scored items still go out
        mailbox.acknowledge.assert_not_called()

    @pytest.mark.asyncio
    async def test_nothing_above_threshold_still_gets_header_and_list(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("3")
        low = {"item_id": "a", "filter_score": 10}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([low], [low])
        telegram.send_issue_digest = AsyncMock(return_value=[])
        curator = self._curator(components, mailbox, newsletter)
        await curator.process_inbox()
        telegram.send_issue_digest.assert_awaited_once_with(
            "Issue", [], total=1, on_sent=curator._mark_sent, passing=0,
        )
        telegram.send_below_threshold.assert_awaited_once_with([low], 50, earlier=0)
        mailbox.acknowledge.assert_called_once_with("3")

    @pytest.mark.asyncio
    async def test_links_scored_elsewhere_are_counted_not_listed(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("5")
        old = {"item_id": "old", "filter_score": 15}  # scored before, e.g. via a feed
        new = {"item_id": "new", "filter_score": 25}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([old, new], [new])
        telegram.send_issue_digest = AsyncMock(return_value=[])
        curator = self._curator(components, mailbox, newsletter)
        await curator.process_inbox()
        telegram.send_below_threshold.assert_awaited_once_with([new], 50, earlier=1)

    @pytest.mark.asyncio
    async def test_item_opened_by_hand_is_not_delivered_again(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("12")
        opened = {"item_id": "o", "filter_score": 60, "sent_to_telegram": None, "telegram_message_id": 9}
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([opened], [])
        curator = self._curator(components, mailbox, newsletter)
        await curator.process_inbox()
        telegram.send_issue_digest.assert_not_awaited()
        mailbox.acknowledge.assert_called_once_with("12")

    @pytest.mark.asyncio
    async def test_issue_with_no_scored_links_sends_nothing(self, components):
        twitter, claude, telegram, db = components
        mailbox = self._mailbox("2")
        newsletter = MagicMock()
        newsletter.from_email.return_value = self._result([], [])
        curator = self._curator(components, mailbox, newsletter)
        await curator.process_inbox()
        telegram.send_issue_digest.assert_not_awaited()
        mailbox.acknowledge.assert_called_once_with("2")

    @pytest.mark.asyncio
    async def test_overlapping_runs_are_serialised(self, components):
        import asyncio
        twitter, claude, telegram, db = components
        mailbox = MagicMock()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_fetch(limit):
            # Runs in a worker thread; block until the test releases it
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
            return []
        mailbox.fetch_unseen.side_effect = slow_fetch
        curator = self._curator(components, mailbox, MagicMock())

        first = asyncio.create_task(curator.process_inbox())
        await asyncio.sleep(0.05)
        second = await curator.process_inbox()
        assert second.get("busy") is True
        release.set()
        assert (await first)["emails"] == 0
        mailbox.fetch_unseen.assert_called_once()

    @pytest.mark.asyncio
    async def test_daily_run_processes_inbox_after_digest(self, components):
        twitter, claude, telegram, db = components
        twitter.fetch_timeline.return_value = []
        db.get_favorite_authors.return_value = []
        mailbox = MagicMock()
        mailbox.fetch_unseen.return_value = []
        curator = self._curator(components, mailbox, MagicMock())

        stats = await curator.run_daily_curation()

        assert stats["inbox"] == {"emails": 0, "entries": 0, "sent": 0}

    def test_score_items_flags_only_passing_items_for_resend(self, components):
        from src.claude_filter import ClaudeFilter
        twitter, _, telegram, db = components
        claude = ClaudeFilter(api_key="x")
        claude.score_tweets = MagicMock(return_value=[
            {"item_id": "hi", "score": 55, "reason": ""}, {"item_id": "lo", "score": 54, "reason": ""},
        ])
        curator = DailyCurator(
            twitter=twitter, claude=claude, telegram=telegram, db=db, filter_threshold=55,
        )
        items = [
            {"item_id": i, "author_username": "a", "text": i} for i in ("hi", "lo", "unscored")
        ]
        assert curator.score_items(items) is items  # all returned and saved
        db.save_items.assert_called_once_with(items)
        assert [i["filtered"] for i in items] == [True, False, False]

    def test_score_items_uses_profile_and_saves(self, components, mock_embedding_manager):
        twitter, claude, telegram, db = components
        curator = self._curator(components, None, None)
        curator.embedding_manager = mock_embedding_manager
        items = [{"item_id": "n1", "text": "t"}]
        curator.score_items(items)
        claude.filter_tweets.assert_called_once()
        assert claude.filter_tweets.call_args[1]["threshold"] == curator.default_threshold
        db.save_items.assert_called_once_with(items)


# --- _expand_reply_parents ---

def _reply(item_id, author, parent_id=None, conv="c1"):
    t = {"item_id": item_id, "author_username": author, "text": f"t{item_id}",
         "created_at": f"2025-01-15T10:{int(item_id) % 60:02d}:00+00:00",
         "raw_data": {"conversation_id": conv, "referenced_tweets": None}}
    if parent_id:
        t["raw_data"]["referenced_tweets"] = [{"type": "replied_to", "id": parent_id}]
        t["reply_to"] = {"item_id": parent_id, "author_username": "?", "text": "?"}
    return t


class TestExpandReplyParents:
    def test_walks_chain_one_lookup_per_level(self, curator):
        # 3 replies to 2 (known in db, unscored) replies to 1 (fetched) → root
        curator.db.get_items.side_effect = lambda ids: (
            {"2": _reply("2", "bob", "1")} if "2" in ids else {}
        )
        curator.twitter.fetch_tweets.return_value = [_reply("1", "carol")]

        parents = curator._expand_reply_parents([_reply("3", "alice", "2")], max_depth=5)

        assert [p["item_id"] for p in parents] == ["2", "1"]
        assert parents[0]["replied_by"] == ["alice"]
        assert parents[1]["replied_by"] == ["bob"]
        # level 1 came from the db (no API call); level 2 was fetched
        curator.twitter.fetch_tweets.assert_called_once_with(["1"])

    def test_depth_cap(self, curator):
        curator.db.get_items.return_value = {}
        curator.twitter.fetch_tweets.side_effect = lambda ids: [
            _reply(i, "x", str(int(i) - 1)) for i in ids
        ]
        parents = curator._expand_reply_parents([_reply("10", "a", "9")], max_depth=2)
        assert [p["item_id"] for p in parents] == ["9", "8"]

    def test_shared_parent_fetched_once_with_all_repliers(self, curator):
        curator.db.get_items.return_value = {}
        curator.twitter.fetch_tweets.return_value = [_reply("1", "root")]
        parents = curator._expand_reply_parents(
            [_reply("2", "bob", "1"), _reply("3", "alice", "1"), _reply("4", "zed")],
            max_depth=5,
        )
        assert [p["item_id"] for p in parents] == ["1"]
        assert parents[0]["replied_by"] == ["alice", "bob"]
        assert curator.twitter.fetch_tweets.call_args[0][0] == ["1"]

    def test_parent_already_in_batch_not_fetched_but_attributed(self, curator):
        root = _reply("1", "root")
        parents = curator._expand_reply_parents(
            [root, _reply("2", "bob", "1")], max_depth=5
        )
        assert parents == []
        curator.twitter.fetch_tweets.assert_not_called()
        assert root["replied_by"] == ["bob"]

    def test_shared_parent_met_at_two_depths_merges_repliers(self, curator):
        # alice → 1 directly; bob → 2 → 1. Parent 1 is fetched at depth 1
        # (for alice) and met again at depth 2 (via 2): both repliers kept.
        curator.db.get_items.return_value = {}
        curator.twitter.fetch_tweets.side_effect = lambda ids: [
            {"1": _reply("1", "root"), "2": _reply("2", "carol", "1")}[i] for i in ids
        ]
        parents = curator._expand_reply_parents(
            [_reply("3", "alice", "1"), _reply("4", "bob", "2")], max_depth=5
        )
        by_id = {p["item_id"]: p for p in parents}
        assert by_id["1"]["replied_by"] == ["alice", "carol"]
        assert by_id["2"]["replied_by"] == ["bob"]

    def test_lookup_failure_keeps_batch(self, curator):
        curator.db.get_items.return_value = {}
        curator.twitter.fetch_tweets.side_effect = RuntimeError("rate limited")
        assert curator._expand_reply_parents([_reply("2", "bob", "1")], max_depth=5) == []

    def test_fetch_failure_keeps_stored_parents(self, curator):
        # Two replies: parent 1 is stored, parent 9 must come from X, which fails.
        curator.db.get_items.return_value = {"1": _reply("1", "root", "0")}
        curator.twitter.fetch_tweets.side_effect = RuntimeError("timeout")
        parents = curator._expand_reply_parents(
            [_reply("2", "bob", "1"), _reply("10", "amy", "9")], max_depth=5
        )
        assert [p["item_id"] for p in parents] == ["1"]
        assert parents[0]["replied_by"] == ["bob"]
        assert curator.db.get_items.call_count == 1  # stops walking after the failure

    def test_unavailable_parent_stops_chain(self, curator):
        curator.db.get_items.return_value = {}
        curator.twitter.fetch_tweets.return_value = []  # deleted / protected
        assert curator._expand_reply_parents([_reply("2", "bob", "1")], max_depth=5) == []

    @pytest.mark.asyncio
    async def test_parents_scored_and_grouped_with_reply(self, curator):
        reply = _reply("2", "alice", "1")
        parent = _reply("1", "bob")
        curator.twitter.fetch_timeline.return_value = [reply]
        curator.twitter.fetch_user_tweets.return_value = []
        curator.twitter.fetch_tweets.return_value = [parent]
        curator.db.get_items.return_value = {}
        curator.db.get_favorite_authors.return_value = []
        curator.db.get_muted_authors.return_value = []
        curator.db.get_blocked_keywords.return_value = []

        def score(tweets, **kw):
            out = []
            for t in tweets:
                t = dict(t, filter_reason="r", filter_score=90 if t["item_id"] == "1" else 10)
                out.append(t)
            return out
        curator.claude.filter_tweets.side_effect = score

        async def mock_digest(groups, **kw):
            return [(t, 1) for g in groups for t in g]
        curator.telegram.send_daily_digest.side_effect = mock_digest

        stats = await curator.run_daily_curation()

        scored_ids = {t["item_id"] for t in curator.claude.filter_tweets.call_args[0][0]}
        assert scored_ids == {"1", "2"}
        assert stats["reply_parents"] == 1
        groups = curator.telegram.send_daily_digest.call_args[0][0]
        sent = [t["item_id"] for g in groups for t in g]
        assert "1" in sent  # parent passed on its own merits
        saved = {t["item_id"] for t in curator.db.save_items.call_args[0][0]}
        assert saved == {"1", "2"}  # the low-scoring reply is stored too

    @pytest.mark.asyncio
    async def test_disabled_when_depth_zero(self, components):
        twitter, claude, telegram, db = components
        c = DailyCurator(twitter=twitter, claude=claude, telegram=telegram, db=db,
                         reply_parent_depth=0)
        twitter.fetch_timeline.return_value = [_reply("2", "alice", "1")]
        twitter.fetch_user_tweets.return_value = []
        db.get_favorite_authors.return_value = []
        db.get_muted_authors.return_value = []
        db.get_blocked_keywords.return_value = []
        claude.filter_tweets.return_value = []
        await c.run_daily_curation()
        twitter.fetch_tweets.assert_not_called()


# --- "rest are meh" ---

class TestMeh:
    def _sent(self, *ids, exploration=()):
        return [{
            "item_id": i, "sent_to_telegram": "2026-11-22T01:00:00+00:00",
            "telegram_message_id": 100 + n, "exploration": i in exploration,
        } for n, i in enumerate(ids)]

    def test_marks_everything_unengaged_including_exploration(self, curator):
        from datetime import datetime, timezone
        curator.db.get_sent_items.return_value = self._sent("a", "b", "x", exploration=("x",))
        curator.db.get_engaged_ids.return_value = {"a"}
        curator.db.save_signals.return_value = 2

        since = datetime(2026, 11, 22, 1, tzinfo=timezone.utc)
        until = datetime(2026, 11, 22, 1, 10, tzinfo=timezone.utc)
        assert curator.mark_rest_meh(since, until) == 2

        assert curator.db.get_sent_items.call_args[0] == (since.isoformat(), until.isoformat())
        rows = curator.db.save_signals.call_args[0][0]
        assert {(r["item_id"], r["value"], r["source"]) for r in rows} == {("b", "skip", "meh"), ("x", "skip", "meh")}

    def test_nothing_sent_writes_nothing(self, curator):
        from datetime import datetime, timezone
        curator.db.get_sent_items.return_value = []
        now = datetime.now(timezone.utc)
        assert curator.mark_rest_meh(now, now) == 0
        curator.db.save_signals.assert_not_called()

    @pytest.mark.asyncio
    async def test_daily_run_ends_with_footer_when_something_was_sent(self, curator):
        curator._curate_twitter = AsyncMock(side_effect=lambda stats: stats.__setitem__("sent", 3))
        curator.telegram.send_digest_footer = AsyncMock()
        await curator.run_daily_curation()
        curator.telegram.send_digest_footer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_footer_when_nothing_sent(self, curator):
        curator._curate_twitter = AsyncMock()
        curator.telegram.send_digest_footer = AsyncMock()
        await curator.run_daily_curation()
        curator.telegram.send_digest_footer.assert_not_awaited()


# --- event loop stays free; deliveries recorded one by one ---

class TestCurationOffLoop:
    @staticmethod
    def _setup(curator, n=3):
        tweets = [{"item_id": str(i), "author_username": f"a{i}", "text": "t"} for i in range(n)]
        curator.twitter.fetch_user_tweets.return_value = []
        curator.db.get_favorite_authors.return_value = []
        curator.db.get_muted_authors.return_value = []
        curator.db.get_blocked_keywords.return_value = []
        curator.claude.filter_tweets.side_effect = lambda items, **kw: [
            dict(t, filter_score=90) for t in items
        ]
        return tweets

    @pytest.mark.asyncio
    async def test_blocking_fetch_does_not_block_the_loop(self, curator):
        import asyncio
        import threading
        tweets = self._setup(curator)
        release = threading.Event()
        fetch_threads = []

        def slow_fetch(**kw):
            fetch_threads.append(threading.get_ident())
            assert release.wait(5), "loop never got to release the fetch"
            return tweets
        curator.twitter.fetch_timeline.side_effect = slow_fetch

        async def digest(groups, on_sent=None, **kw):
            return []
        curator.telegram.send_daily_digest.side_effect = digest

        run = asyncio.create_task(curator.run_daily_curation())
        # While the fetch blocks, the loop still runs other coroutines.
        for _ in range(50):
            await asyncio.sleep(0.01)
            if fetch_threads:
                break
        assert fetch_threads and fetch_threads[0] != threading.get_ident()
        assert not run.done()
        release.set()
        stats = await asyncio.wait_for(run, 5)
        assert stats["filtered"] == 3

    @pytest.mark.asyncio
    async def test_each_delivery_marked_before_a_later_failure(self, curator):
        tweets = self._setup(curator)
        curator.twitter.fetch_timeline.return_value = tweets

        async def digest(groups, on_sent=None, **kw):
            flat = [t for g in groups for t in g]
            await on_sent(flat[0], 100)
            await on_sent(flat[1], 101)
            raise RuntimeError("Telegram died mid-batch")
        curator.telegram.send_daily_digest.side_effect = digest

        stats = await curator.run_daily_curation()

        marked = [c.args for c in curator.db.mark_item_sent.call_args_list]
        assert len(marked) == 2 and {m[1] for m in marked} == {100, 101}
        assert any("Telegram died" in e for e in stats["errors"])

    @pytest.mark.asyncio
    async def test_mark_failure_is_logged_not_raised(self, curator):
        curator.db.mark_item_sent.side_effect = RuntimeError("db down")
        await curator._mark_sent({"item_id": "x"}, 1)  # no raise

    @pytest.mark.asyncio
    async def test_sent_counts_only_delivered(self, curator):
        tweets = self._setup(curator)
        curator.twitter.fetch_timeline.return_value = tweets

        async def digest(groups, on_sent=None, **kw):
            flat = [t for g in groups for t in g]
            return [(flat[0], 1), (flat[1], None), (flat[2], 3)]
        curator.telegram.send_daily_digest.side_effect = digest
        stats = await curator.run_daily_curation()
        assert stats["sent"] == 2


@pytest.mark.asyncio
async def test_feedback_handler_persists_off_loop():
    import threading
    db = MagicMock()
    seen = []
    db.save_signal.side_effect = lambda **kw: seen.append(threading.get_ident()) or {"id": 9}
    assert await feedback_handler(db, "i", "up", 1) == 9
    assert seen and seen[0] != threading.get_ident()


class TestInboxEssays:
    _curator = TestInbox._curator
    _mailbox = staticmethod(TestInbox._mailbox)
    _result = staticmethod(TestInbox._result)

    def _essay_run(self, components, score):
        twitter, claude, telegram, db = components
        essay = {"item_id": "blog_e", "filter_score": score}
        newsletter = MagicMock()
        newsletter.from_email.return_value = {
            **self._result([essay], [essay], entries=8), "kind": "essay",
        }
        telegram.send_issue_header = AsyncMock(return_value=True)
        telegram.send_issue_digest = AsyncMock(return_value=[(essay, 77)])
        curator = self._curator(components, self._mailbox("5"), newsletter)
        return curator, telegram, essay

    @pytest.mark.asyncio
    async def test_below_threshold_essay(self, components):
        curator, telegram, essay = self._essay_run(components, 20)

        summary = await curator.process_inbox()

        telegram.send_issue_header.assert_awaited_once_with("Issue", total=8, passing=0, essay=essay)
        telegram.send_below_threshold.assert_awaited_once_with([essay], 50)
        telegram.send_issue_digest.assert_not_awaited()
        mail = curator.newsletter.from_email.call_args.args[0]
        assert curator.newsletter.mark_issue.call_args_list == [
            call(mail, header_sent=True), call(mail, essay_listed=True),
        ]
        curator.mailbox.acknowledge.assert_called_once_with("5")
        curator.newsletter.forget_email.assert_called_once_with(mail)
        assert summary["sent"] == 0

    @pytest.mark.asyncio
    async def test_passing_essay(self, components):
        curator, telegram, essay = self._essay_run(components, 80)

        summary = await curator.process_inbox()

        telegram.send_issue_header.assert_awaited_once_with("Issue", total=8, passing=1, essay=essay)
        telegram.send_below_threshold.assert_not_awaited()
        telegram.send_issue_digest.assert_awaited_once_with(
            "Issue", [essay], total=8, on_sent=curator._mark_sent, passing=1,
            essay=essay, header=False,
        )
        assert summary["sent"] == 1
        curator.mailbox.acknowledge.assert_called_once_with("5")

    @pytest.mark.asyncio
    async def test_failed_header_keeps_email_and_is_retried(self, components):
        curator, telegram, essay = self._essay_run(components, 20)
        telegram.send_issue_header.return_value = False

        await curator.process_inbox()
        curator.mailbox.acknowledge.assert_not_called()
        telegram.send_below_threshold.assert_not_awaited()

        # Retry: the essay is known now (not fresh), the header still goes out
        curator.newsletter.from_email.return_value = {
            **self._result([essay], [], entries=8), "kind": "essay",
        }
        telegram.send_issue_header.return_value = True
        await curator.process_inbox()
        assert telegram.send_issue_header.await_count == 2
        telegram.send_below_threshold.assert_awaited_once_with([essay], 50)
        curator.mailbox.acknowledge.assert_called_once_with("5")

    @pytest.mark.asyncio
    async def test_undelivered_essay_retry_skips_header(self, components):
        curator, telegram, essay = self._essay_run(components, 80)
        telegram.send_issue_digest.return_value = []

        await curator.process_inbox()
        curator.mailbox.acknowledge.assert_not_called()

        telegram.send_issue_digest.return_value = [(essay, 78)]
        curator.newsletter.from_email.return_value = {
            **curator.newsletter.from_email.return_value, "header_sent": True,
        }
        await curator.process_inbox()
        telegram.send_issue_header.assert_awaited_once()
        assert telegram.send_issue_digest.await_count == 2
        curator.mailbox.acknowledge.assert_called_once_with("5")

    @pytest.mark.asyncio
    async def test_failed_listing_keeps_email_and_retries_only_the_list(self, components):
        curator, telegram, essay = self._essay_run(components, 20)
        telegram.send_below_threshold.return_value = False

        await curator.process_inbox()
        curator.mailbox.acknowledge.assert_not_called()
        mail = curator.newsletter.from_email.call_args.args[0]
        assert curator.newsletter.mark_issue.call_args_list == [call(mail, header_sent=True)]

        curator.newsletter.from_email.return_value = {
            **self._result([essay], [], entries=8), "kind": "essay", "header_sent": True,
        }
        telegram.send_below_threshold.return_value = True
        await curator.process_inbox()
        telegram.send_issue_header.assert_awaited_once()
        assert telegram.send_below_threshold.await_count == 2
        curator.mailbox.acknowledge.assert_called_once_with("5")

    @pytest.mark.asyncio
    async def test_unscored_essay_waits(self, components):
        curator, telegram, essay = self._essay_run(components, None)
        await curator.process_inbox()
        telegram.send_issue_header.assert_not_awaited()
        curator.mailbox.acknowledge.assert_not_called()

    @pytest.mark.asyncio
    async def test_digest_header_counts_distinct_links(self, components):
        twitter, claude, telegram, db = components
        low = {"item_id": "blog_l", "filter_score": 20}
        newsletter = MagicMock()
        # 8 extracted entries, two of which resolved to the same article
        newsletter.from_email.return_value = {**self._result([low] * 7, [low], entries=8), "kind": "digest"}
        telegram.send_issue_digest = AsyncMock(return_value=[])
        curator = self._curator(components, self._mailbox("6"), newsletter)

        await curator.process_inbox()

        assert telegram.send_issue_digest.await_args.kwargs["total"] == 7


class TestDigestListingDurable:
    _curator = TestInbox._curator
    _mailbox = staticmethod(TestInbox._mailbox)

    def _run(self, components, low, own, listed=()):
        twitter, claude, telegram, db = components
        newsletter = MagicMock()
        newsletter.from_email.return_value = {
            "title": "Issue", "kind": "digest", "entries": 1, "items": [low],
            "fresh_ids": set(), "own_ids": set(own), "listed_ids": set(listed),
        }
        telegram.send_issue_digest = AsyncMock(return_value=[])
        return self._curator(components, self._mailbox("9"), newsletter), telegram

    @pytest.mark.asyncio
    async def test_scored_before_a_crash_is_still_listed(self, components):
        low = {"item_id": "low", "filter_score": 20}
        curator, telegram = self._run(components, low, own={"low"})

        await curator.process_inbox()

        telegram.send_below_threshold.assert_awaited_once_with([low], 50, earlier=0)
        mail = curator.newsletter.from_email.call_args.args[0]
        curator.newsletter.mark_issue.assert_called_once_with(mail, listed_ids=["low"])
        curator.mailbox.acknowledge.assert_called_once_with("9")

    @pytest.mark.asyncio
    async def test_already_listed_is_only_counted(self, components):
        low = {"item_id": "low", "filter_score": 20}
        curator, telegram = self._run(components, low, own={"low"}, listed={"low"})

        await curator.process_inbox()

        telegram.send_issue_digest.assert_not_awaited()
        telegram.send_below_threshold.assert_not_awaited()
        curator.newsletter.mark_issue.assert_not_called()
        curator.mailbox.acknowledge.assert_called_once_with("9")

    @pytest.mark.asyncio
    async def test_failed_list_keeps_the_email(self, components):
        low = {"item_id": "low", "filter_score": 20}
        curator, telegram = self._run(components, low, own={"low"})
        telegram.send_below_threshold.return_value = False

        await curator.process_inbox()

        curator.newsletter.mark_issue.assert_not_called()
        curator.mailbox.acknowledge.assert_not_called()

    @pytest.mark.asyncio
    async def test_scored_elsewhere_is_not_listed(self, components):
        low = {"item_id": "low", "filter_score": 20}
        curator, telegram = self._run(components, low, own=set())

        await curator.process_inbox()

        telegram.send_below_threshold.assert_not_awaited()
        curator.mailbox.acknowledge.assert_called_once_with("9")
