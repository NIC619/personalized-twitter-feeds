"""Tests for DatabaseClient."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.database import DatabaseClient


@pytest.fixture
def db():
    """DatabaseClient with mocked Supabase client."""
    with patch("src.database.create_client") as mock_create:
        mock_client = MagicMock()
        mock_create.return_value = mock_client
        client = DatabaseClient(url="https://fake.supabase.co", key="fake-key")
    return client


# --- get_signals_for_profile (paginated) ---

class TestSignalsForProfile:
    def test_paginates_past_1000_rows(self, db):
        pages = [[{"id": i} for i in range(1000)], [{"id": i} for i in range(1000, 1500)]]
        q = db.client.table.return_value.select.return_value.in_.return_value.order.return_value.order.return_value
        q.range.return_value.execute.side_effect = [MagicMock(data=p) for p in pages]

        rows = db.get_signals_for_profile(limit=4000)

        assert len(rows) == 1500
        assert [c[0] for c in q.range.call_args_list] == [(0, 999), (1000, 1999)]

    def test_honours_limit(self, db):
        q = db.client.table.return_value.select.return_value.in_.return_value.order.return_value.order.return_value
        q.range.return_value.execute.return_value = MagicMock(data=[{"id": i} for i in range(300)])
        assert len(db.get_signals_for_profile(limit=300)) == 300
        assert q.range.call_args_list[0][0] == (0, 299)

    def test_get_voted_ids_paginates_many_votes_per_item(self, db):
        # select → in_(kind) → in_(item_id) → in_(value) → order
        q = db.client.table.return_value.select.return_value.in_.return_value.in_.return_value.in_.return_value.order.return_value
        pages = [[{"item_id": f"i{n % 150}"} for n in range(1000)], [{"item_id": "i199"}]]
        q.range.return_value.execute.side_effect = [MagicMock(data=p) for p in pages]
        voted = db.get_voted_ids([f"i{n}" for n in range(200)])
        assert len(voted) == 151 and "i199" in voted
        assert [c[0] for c in q.range.call_args_list] == [(0, 999), (1000, 1999)]
        assert db.get_voted_ids([]) == set()

    def test_get_engaged_ids_counts_votes_and_opens_without_value_filter(self, db):
        # select → in_(kind) → in_(item_id) → order (no value filter)
        q = db.client.table.return_value.select.return_value.in_.return_value.in_.return_value.order.return_value
        q.range.return_value.execute.return_value = MagicMock(data=[{"item_id": "a"}, {"item_id": "a"}])
        assert db.get_engaged_ids(["a", "b"]) == {"a"}
        kinds = db.client.table.return_value.select.return_value.in_.call_args_list[0][0]
        assert kinds == ("kind", ["vote", "open"])

    def test_get_sent_items_paginates(self, db):
        q = (db.client.table.return_value.select.return_value.gte.return_value.lte.return_value
             .order.return_value.order.return_value)
        pages = [[{"item_id": str(n), "sent_to_telegram": "2026-11-20T01:00:00+00:00"} for n in range(1000)],
                 [{"item_id": "last", "sent_to_telegram": "2026-11-21T01:00:00+00:00"}]]
        q.range.return_value.execute.side_effect = [MagicMock(data=p) for p in pages]
        rows = db.get_sent_items("2026-11-12T00:00:00+00:00", "2026-11-22T00:00:00+00:00")
        assert len(rows) == 1001 and rows[-1]["item_id"] == "last"

    def test_get_latest_profiles_paginates(self, db):
        q = db.client.table.return_value.select.return_value.order.return_value.order.return_value
        pages = [[{"id": 2000 - n, "domain": f"d{n % 12}", "version": 200 - n // 12} for n in range(1000)],
                 [{"id": 1, "domain": "rare", "version": 1}]]
        q.range.return_value.execute.side_effect = [MagicMock(data=p) for p in pages]
        latest = db.get_latest_profiles()
        assert "rare" in latest and len(latest) == 13
        assert latest["d0"]["version"] == 200


# --- save_items ---

class TestSaveTweets:
    def test_empty_input(self, db):
        result = db.save_items([])
        assert result == []

    def test_record_construction(self, db, sample_tweet):
        mock_result = MagicMock()
        mock_result.data = [{"item_id": "123456789"}]
        db.client.table.return_value.upsert.return_value.execute.return_value = mock_result

        db.save_items([sample_tweet])

        call_args = db.client.table.return_value.upsert.call_args
        records = call_args[0][0]
        assert len(records) == 1
        rec = records[0]
        assert rec["item_id"] == "123456789"
        assert rec["author_username"] == "vitalikbuterin"
        assert rec["author_name"] == "Vitalik Buterin"
        assert rec["text"] == "New EIP proposal for blob fee market adjustments"
        assert rec["is_retweet"] is False
        assert rec["metrics"] == sample_tweet["metrics"]

    def test_optional_fields_default(self, db):
        minimal = {
            "item_id": "1",
            "author_username": "a",
            "author_name": "A",
            "text": "hi",
            "created_at": "2025-01-01T00:00:00",
            "url": "https://twitter.com/a/status/1",
        }
        mock_result = MagicMock()
        mock_result.data = [{"item_id": "1"}]
        db.client.table.return_value.upsert.return_value.execute.return_value = mock_result

        db.save_items([minimal])

        call_args = db.client.table.return_value.upsert.call_args
        rec = call_args[0][0][0]
        assert rec["is_retweet"] is False
        assert rec["filtered"] is False
        assert rec["filter_score"] is None
        assert rec["filter_reason"] is None


# --- save_feedback ---

class TestSignals:
    def test_save_signal_record(self, db):
        mock_result = MagicMock()
        mock_result.data = [{"id": 1}]
        db.client.table.return_value.insert.return_value.execute.return_value = mock_result

        db.save_signal("123", "vote", value="up", strength=2, reason="why", source="reaction", telegram_message_id=42)

        db.client.table.assert_called_with("signals")
        rec = db.client.table.return_value.insert.call_args[0][0]
        assert rec == {
            "item_id": "123", "kind": "vote", "value": "up", "strength": 2,
            "reason": "why", "source": "reaction", "telegram_message_id": 42,
        }

    def test_save_signal_with_created_at(self, db):
        db.client.table.return_value.insert.return_value.execute.return_value = MagicMock(data=[])
        db.save_signal("1", "vote", value="up", created_at="2026-01-01T00:00:00+00:00")
        rec = db.client.table.return_value.insert.call_args[0][0]
        assert rec["created_at"] == "2026-01-01T00:00:00+00:00"

    def test_update_latest_vote_reason_none(self, db):
        chain = db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[])
        assert db.update_latest_vote_reason("1", "r") is False
        db.client.table.return_value.update.assert_not_called()

    def test_update_latest_vote_reason_updates(self, db):
        chain = db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[{"id": 9}])
        assert db.update_latest_vote_reason("1", "r") is True
        db.client.table.return_value.update.assert_called_once_with({"reason": "r"})
        db.client.table.return_value.update.return_value.eq.assert_called_once_with("id", 9)

    @pytest.mark.parametrize("expect,ok", [
        ({"expect_vote": "up", "expect_strength": 2, "expect_message_id": 7}, True),
        ({"expect_vote": "down"}, False),
        ({"expect_vote": "up", "expect_strength": 1}, False),
        ({"expect_message_id": 8}, False),
    ])
    def test_update_latest_vote_reason_checks_expected_vote(self, db, expect, ok):
        chain = db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[
            {"id": 9, "value": "up", "strength": 2, "telegram_message_id": 7}
        ])
        assert db.update_latest_vote_reason("1", "r", **expect) is ok
        assert db.client.table.return_value.update.called is ok

    def test_update_latest_vote_reason_rejects_row_without_message_id(self, db):
        chain = db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[
            {"id": 9, "value": "up", "strength": 1, "telegram_message_id": None}
        ])
        assert db.update_latest_vote_reason("1", "r", expect_message_id=7) is False
        db.client.table.return_value.update.assert_not_called()

    def test_update_latest_vote_reason_false_when_no_row_updated(self, db):
        chain = db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[{"id": 9, "value": "up", "strength": 1}])
        db.client.table.return_value.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
        assert db.update_latest_vote_reason("1", "r") is False


# --- toggle_favorite ---

class TestToggleFavorite:
    def test_muted_to_unmuted(self, db):
        db.is_muted_author = MagicMock(return_value=True)
        db.remove_muted_author = MagicMock()

        result = db.toggle_favorite("SomeUser")

        assert result == "unmuted"
        db.remove_muted_author.assert_called_once_with("someuser")

    def test_default_to_favorited(self, db):
        db.is_muted_author = MagicMock(return_value=False)
        db.save_favorite_author = MagicMock()

        result = db.toggle_favorite("SomeUser")

        assert result == "favorited"
        db.save_favorite_author.assert_called_once_with("someuser")

    def test_strips_at_prefix(self, db):
        db.is_muted_author = MagicMock(return_value=False)
        db.save_favorite_author = MagicMock()

        db.toggle_favorite("@SomeUser")

        db.save_favorite_author.assert_called_once_with("someuser")


class TestRemoveFavoriteAuthor:
    def _delete(self, db, rows):
        q = db.client.table.return_value.delete.return_value.eq.return_value
        q.execute.return_value = MagicMock(data=rows)
        return db.client.table.return_value.delete.return_value.eq

    def test_reports_removed(self, db):
        eq = self._delete(db, [{"username": "someuser"}])
        assert db.remove_favorite_author("@SomeUser") is True
        eq.assert_called_once_with("username", "someuser")

    def test_reports_not_starred(self, db):
        self._delete(db, [])
        assert db.remove_favorite_author("someuser") is False


# --- toggle_mute ---

class TestToggleMute:
    def test_favorited_to_unfavorited(self, db):
        db.is_favorite_author = MagicMock(return_value=True)
        db.remove_favorite_author = MagicMock()

        result = db.toggle_mute("SomeUser")

        assert result == "unfavorited"
        db.remove_favorite_author.assert_called_once_with("someuser")

    def test_default_to_muted(self, db):
        db.is_favorite_author = MagicMock(return_value=False)
        db.save_muted_author = MagicMock()

        result = db.toggle_mute("SomeUser")

        assert result == "muted"
        db.save_muted_author.assert_called_once_with("someuser")


# --- get_author_stats ---

class TestGetAuthorStats:
    def _setup(self, db, rows, favorites=None, muted=None):
        """Wire mocked vote rows (signals with embedded item) and author lists."""
        db._vote_rows = MagicMock(return_value=rows)
        db.get_favorite_authors = MagicMock(return_value=favorites or [])
        db.get_muted_authors = MagicMock(return_value=muted or [])

    def test_weighted_score_calculation(self, db):
        rows = [
            {"id": 1, "value": "up", "items": {"author_username": "alice", "is_retweet": False, "filter_score": 80}},
            {"id": 2, "value": "down", "items": {"author_username": "alice", "is_retweet": False, "filter_score": 80}},
        ]
        self._setup(db, rows)

        stats = db.get_author_stats()

        assert len(stats) == 1
        s = stats[0]
        assert s["author_username"] == "alice"
        assert s["up"] == 1 and s["down"] == 1
        assert s["weighted_up"] == 1.0 and s["weighted_down"] == 1.0
        assert s["weighted_score"] == pytest.approx(0.5)
        assert s["avg_filter_score"] == 80.0

    def test_changed_vote_counts_once(self, db):
        item = {"author_username": "alice", "is_retweet": False, "filter_score": 80}
        self._setup(db, [  # oldest first
            {"id": 1, "item_id": "A", "value": "down", "items": item},
            {"id": 2, "item_id": "A", "value": "up", "items": item},
        ])
        s = db.get_author_stats()[0]
        assert (s["up"], s["down"], s["total_votes"]) == (1, 0, 1)

    def test_retweet_half_weight(self, db):
        rows = [{"id": 1, "value": "up", "items": {"author_username": "bob", "is_retweet": True, "filter_score": 70}}]
        self._setup(db, rows)
        s = db.get_author_stats()[0]
        assert s["weighted_up"] == 0.5
        assert s["weighted_score"] == pytest.approx(1.0)

    def test_retweet_credits_original_author_and_retweeter(self, db):
        # New shape: the item IS the original; raw_data.retweeted_by names the sharer
        rows = [{"id": 1, "value": "up", "items": {
            "author_username": "bob", "is_retweet": True, "filter_score": 70,
            "retweeted_by": {"author_username": "Alice"}, "retweeted_from": None,
        }}]
        self._setup(db, rows)
        by_name = {s["author_username"]: s for s in db.get_author_stats()}
        assert by_name["bob"]["weighted_up"] == 1.0
        assert by_name["alice"]["weighted_up"] == 0.5
        assert by_name["alice"]["up"] == 1

    def test_legacy_retweet_row_credits_original_from_retweeted_from(self, db):
        # Old shape: the item is the retweet (author = retweeter), original in retweeted_from
        rows = [{"id": 1, "value": "down", "items": {
            "author_username": "alice", "is_retweet": True, "filter_score": 20,
            "retweeted_by": None, "retweeted_from": {"author_username": "bob"},
        }}]
        self._setup(db, rows)
        by_name = {s["author_username"]: s for s in db.get_author_stats()}
        assert by_name["bob"]["weighted_down"] == 1.0
        assert by_name["alice"]["weighted_down"] == 0.5

    def test_favorite_and_muted_flags(self, db):
        rows = [
            {"id": 1, "value": "up", "items": {"author_username": "fav_user", "is_retweet": False, "filter_score": 90}},
            {"id": 2, "value": "down", "items": {"author_username": "muted_user", "is_retweet": False, "filter_score": 30}},
        ]
        self._setup(db, rows, favorites=["fav_user"], muted=["muted_user"])
        by_name = {s["author_username"]: s for s in db.get_author_stats()}
        assert by_name["fav_user"]["is_favorite"] is True
        assert by_name["fav_user"]["is_muted"] is False
        assert by_name["muted_user"]["is_muted"] is True

    def test_orphaned_vote_skipped(self, db):
        rows = [
            {"id": 1, "value": "up", "items": None},
            {"id": 2, "value": "up", "items": {"author_username": "alice", "is_retweet": False, "filter_score": 80}},
        ]
        self._setup(db, rows)
        assert len(db.get_author_stats()) == 1

    def test_sorted_by_weighted_score_desc(self, db):
        rows = [
            {"id": 1, "value": "up", "items": {"author_username": "low", "is_retweet": False, "filter_score": 50}},
            {"id": 2, "value": "down", "items": {"author_username": "low", "is_retweet": False, "filter_score": 50}},
            {"id": 3, "value": "up", "items": {"author_username": "high", "is_retweet": False, "filter_score": 90}},
        ]
        self._setup(db, rows)
        stats = db.get_author_stats()
        assert [s["author_username"] for s in stats] == ["high", "low"]


class TestSaveItemsRecord:
    def test_blog_post_source_and_title(self, db):
        db.client.table.return_value.upsert.return_value.execute.return_value = MagicMock(data=[{}])
        db.save_items([{
            "item_id": "blog_1", "author_username": "example.com", "author_name": "Ex",
            "text": "T\n\nbody", "created_at": "2026-01-01", "url": "https://example.com/p",
            "content_type": "blog_post", "raw_data": {"source": "newsletter"},
            "article": {"title": "T", "body": "body"}, "domain": "ai",
        }])
        rec = db.client.table.return_value.upsert.call_args[0][0][0]
        assert rec["source"] == "newsletter" and rec["title"] == "T" and rec["domain"] == "ai"
        db.client.table.assert_called_with("items")

    def test_tweet_defaults(self, db, sample_tweet):
        db.client.table.return_value.upsert.return_value.execute.return_value = MagicMock(data=[{}])
        db.save_items([sample_tweet])
        rec = db.client.table.return_value.upsert.call_args[0][0][0]
        assert rec["source"] == "twitter" and rec["content_type"] == "tweet"
        assert rec["title"] is None and rec["exploration"] is False


# --- blocked_keywords ---

class TestBlockedKeywords:
    def test_save_normalizes_case_and_whitespace(self, db):
        mock_result = MagicMock()
        mock_result.data = [{"keyword": "client diversity"}]
        db.client.table.return_value.upsert.return_value.execute.return_value = mock_result

        db.save_blocked_keyword("  Client Diversity  ")

        call_args = db.client.table.return_value.upsert.call_args
        record = call_args[0][0]
        assert record == {"keyword": "client diversity"}
        assert call_args.kwargs["on_conflict"] == "keyword"

    def test_save_empty_raises(self, db):
        with pytest.raises(ValueError, match="cannot be empty"):
            db.save_blocked_keyword("   ")

    def test_get_returns_keyword_list(self, db):
        mock_result = MagicMock()
        mock_result.data = [{"keyword": "client diversity"}, {"keyword": "staking marketshare"}]
        db.client.table.return_value.select.return_value.order.return_value.execute.return_value = mock_result

        result = db.get_blocked_keywords()

        assert result == ["client diversity", "staking marketshare"]

    def test_remove_normalizes_case(self, db):
        db.remove_blocked_keyword("  Client Diversity  ")

        eq_call = db.client.table.return_value.delete.return_value.eq
        eq_call.assert_called_once_with("keyword", "client diversity")


# --- error_log ---

class TestErrorLog:
    def test_save_error_log_inserts_record(self, db):
        db.save_error_log(
            source="src.embeddings",
            level="WARNING",
            error_type="HTTPError",
            message="supabase 502",
        )

        insert_call = db.client.table.return_value.insert
        insert_call.assert_called_once()
        record = insert_call.call_args[0][0]
        assert record == {
            "source": "src.embeddings",
            "level": "WARNING",
            "error_type": "HTTPError",
            "message": "supabase 502",
        }

    def test_get_error_logs_in_range_uses_iso_bounds(self, db):
        mock_result = MagicMock()
        mock_result.data = [{"id": 1, "level": "WARNING"}]
        chain = (
            db.client.table.return_value.select.return_value
            .gte.return_value.lt.return_value.order.return_value
        )
        chain.execute.return_value = mock_result

        start = datetime(2026, 3, 1, tzinfo=timezone.utc)
        end = datetime(2026, 4, 1, tzinfo=timezone.utc)
        rows = db.get_error_logs_in_range(start, end)

        assert rows == mock_result.data
        db.client.table.return_value.select.return_value.gte.assert_called_once_with(
            "logged_at", start.isoformat()
        )
        db.client.table.return_value.select.return_value.gte.return_value.lt.assert_called_once_with(
            "logged_at", end.isoformat()
        )


# --- A/B experiment trimming ---


class TestGetScoredIds:
    def test_empty_input(self, db):
        assert db.get_scored_ids([]) == set()
        db.client.table.assert_not_called()

    def test_returns_only_scored_ids(self, db):
        chain = db.client.table.return_value.select.return_value.in_.return_value.not_.is_.return_value
        chain.execute.return_value = MagicMock(data=[{"item_id": "1"}, {"item_id": "3"}])

        result = db.get_scored_ids(["1", "2", "3"])

        assert result == {"1", "3"}
        db.client.table.return_value.select.return_value.in_.assert_called_once_with(
            "item_id", ["1", "2", "3"]
        )

    def test_chunks_large_input(self, db):
        chain = db.client.table.return_value.select.return_value.in_.return_value.not_.is_.return_value
        chain.execute.return_value = MagicMock(data=[])

        db.get_scored_ids([str(i) for i in range(450)], chunk_size=200)

        assert db.client.table.return_value.select.return_value.in_.call_count == 3

    def test_deduplicates_input_ids(self, db):
        chain = db.client.table.return_value.select.return_value.in_.return_value.not_.is_.return_value
        chain.execute.return_value = MagicMock(data=[])

        db.get_scored_ids(["1", "1", "2"])

        db.client.table.return_value.select.return_value.in_.assert_called_once_with(
            "item_id", ["1", "2"]
        )


# --- x_users author cache ---

class TestXUsers:
    def test_get_x_users_only_fresh_rows(self, db):
        q = db.client.table.return_value.select.return_value.in_.return_value.gte.return_value
        q.execute.return_value = MagicMock(data=[{"user_id": "1", "username": "a", "name": "A"}])

        out = db.get_x_users(["1", "2", "1"], max_age_days=30)

        assert out == {"1": {"id": "1", "username": "a", "name": "A"}}
        sel = db.client.table.return_value.select.return_value
        assert sel.in_.call_args[0] == ("user_id", ["1", "2"])
        col, cutoff = sel.in_.return_value.gte.call_args[0]
        age = datetime.now(timezone.utc) - datetime.fromisoformat(cutoff)
        assert col == "updated_at" and 29.9 < age.total_seconds() / 86400 < 30.1

    def test_get_x_users_by_username_fresh_newest_wins(self, db):
        sel = db.client.table.return_value.select.return_value
        named = sel.in_.return_value.not_.is_
        q = named.return_value.gte.return_value.order.return_value
        q.execute.return_value = MagicMock(data=[
            {"user_id": "2", "username": "Alice", "name": "Newer owner"},
            {"user_id": "1", "username": "alice", "name": "Older owner"},
        ])

        out = db.get_x_users_by_username(["@Alice"], max_age_days=30)

        assert named.call_args[0] == ("name", "null")  # handles read from posts are unconfirmed
        assert sel.in_.call_args[0] == ("username_lc", ["alice"])
        assert named.return_value.gte.call_args[0][0] == "updated_at"
        assert named.return_value.gte.return_value.order.call_args == (("updated_at",), {"desc": True})
        assert out == {"alice": {"id": "2", "username": "Alice", "name": "Newer owner"}}
        assert db.get_x_users_by_username([]) == {}

    def test_save_x_users_stamps_and_skips_incomplete(self, db):
        db.save_x_users([{"id": 1, "username": "a", "name": "A"}, {"id": "2", "username": None}])
        records = db.client.table.return_value.upsert.call_args[0][0]
        assert [r["user_id"] for r in records] == ["1"]
        assert records[0]["updated_at"]
        assert db.client.table.return_value.upsert.call_args[1] == {"on_conflict": "user_id", "ignore_duplicates": False}

    def test_save_x_users_without_overwrite_only_inserts(self, db):
        db.save_x_users([{"id": "1", "username": "a", "name": None}], overwrite=False)
        assert db.client.table.return_value.upsert.call_args[1]["ignore_duplicates"] is True


class TestItemMessageChat:
    def test_mark_sent_records_chat(self, db):
        db.mark_item_sent("42", 1654, 999)
        row = db.client.table.return_value.update.call_args[0][0]
        assert (row["telegram_message_id"], row["telegram_chat_id"]) == (1654, 999)

    def test_replacement_keeps_delivery_time(self, db):
        db.mark_item_sent("42", 1655, 999, replacement=True)
        assert db.client.table.return_value.update.call_args[0][0] == {
            "telegram_message_id": 1655, "telegram_chat_id": 999,
        }

    def test_retract_reaction_deletes_only_that_reactions_vote(self, db):
        q = db.client.table.return_value.delete.return_value
        q.eq.return_value = q
        q.execute.return_value = MagicMock(data=[{"id": 1}])
        latest = {"id": 2, "value": "up"}
        with patch.object(db, "latest_vote", return_value=latest):
            assert db.retract_reaction("42", 7) == {"removed": 1, "latest": latest}
        assert [c.args for c in q.eq.call_args_list] == [
            ("item_id", "42"), ("kind", "vote"), ("source", "reaction"), ("telegram_message_id", 7),
        ]

    def test_replaced_reaction_spares_the_new_row(self, db):
        q = db.client.table.return_value.delete.return_value
        q.eq.return_value = q.lt.return_value = q
        q.execute.return_value = MagicMock(data=[])
        db.delete_replaced_reaction("42", 7, new_id=9)
        assert ("source", "reaction") in [c.args for c in q.eq.call_args_list]
        q.lt.assert_called_once_with("id", 9)

    def test_lookup_is_scoped_to_chat(self, db):
        by_id = db.client.table.return_value.select.return_value.eq
        by_chat = by_id.return_value.eq
        by_chat.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
        assert db.get_item_by_message_id(1654, 999) is None
        by_id.assert_called_once_with("telegram_message_id", 1654)
        by_chat.assert_called_once_with("telegram_chat_id", 999)

    def test_lookup_errors_propagate(self, db):
        db.client.table.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            db.get_item_by_message_id(1654, 999)


class TestReasonPromptLink:
    def test_link_updates_vote_row_with_chat_scope(self, db):
        db.link_reason_prompt(7, -100, 555)
        t = db.client.table
        t.assert_called_with("signals")
        t.return_value.update.assert_called_once_with({"prompt_chat_id": -100, "prompt_message_id": 555})
        upd = t.return_value.update.return_value
        upd.eq.assert_called_once_with("id", 7)
        upd.eq.return_value.eq.assert_called_once_with("kind", "vote")

    def test_get_vote_by_prompt_scoped_and_current(self, db):
        sel = db.client.table.return_value.select.return_value
        q = sel.eq.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value
        q.execute.return_value = MagicMock(data=[{"id": 7, "item_id": "42"}])
        with patch.object(db, "_latest_vote_id", return_value=7):
            assert db.get_vote_by_prompt(-100, 555) == {"id": 7, "item_id": "42", "is_latest": True}
        sel.eq.assert_called_once_with("prompt_chat_id", -100)
        sel.eq.return_value.eq.assert_called_once_with("prompt_message_id", 555)
        with patch.object(db, "_latest_vote_id", return_value=8):
            assert db.get_vote_by_prompt(-100, 555)["is_latest"] is False
        q.execute.return_value = MagicMock(data=[])
        assert db.get_vote_by_prompt(-100, 555) is None

    def test_lookup_errors_propagate(self, db):
        db.client.table.side_effect = RuntimeError("down")
        with pytest.raises(RuntimeError):
            db.get_vote_by_prompt(-100, 555)


class TestConditionalReasonWrite:
    def test_conditional_write_is_one_rpc(self, db):
        db.client.rpc.return_value.execute.return_value = MagicMock(data=False)
        assert db.update_vote_reason(9, "why", latest_for="42") is False
        db.client.rpc.assert_called_once_with("set_vote_reason_if_latest", {
            "p_signal_id": 9, "p_item_id": "42", "p_reason": "why",
        })
        db.client.table.return_value.update.assert_not_called()  # no client-side check-then-write

    def test_written_when_latest(self, db):
        db.client.rpc.return_value.execute.return_value = MagicMock(data=True)
        assert db.update_vote_reason(9, "why", latest_for="42") is True

    def test_unconditional_by_default(self, db):
        q = db.client.table.return_value.update.return_value.eq.return_value.eq.return_value
        q.execute.return_value = MagicMock(data=[{"id": 9}])
        assert db.update_vote_reason(9, "why") is True
        db.client.rpc.assert_not_called()


class TestLatestVoteTiebreak:
    """Votes sharing a created_at: every "latest vote" lookup picks the higher
    id, the same order set_vote_reason_if_latest uses (created_at, id)."""

    def _chain(self, db):
        return db.client.table.return_value.select.return_value.eq.return_value.eq.return_value

    def test_latest_vote_id_orders_by_created_at_then_id(self, db):
        eqs = self._chain(db)
        eqs.order.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(data=[{"id": 2}])
        assert db._latest_vote_id("42") == 2
        eqs.order.assert_called_once_with("created_at", desc=True)
        eqs.order.return_value.order.assert_called_once_with("id", desc=True)

    def test_update_latest_vote_reason_same_tiebreak(self, db):
        eqs = self._chain(db)
        eqs.order.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
        db.update_latest_vote_reason("42", "why")
        eqs.order.assert_called_once_with("created_at", desc=True)
        eqs.order.return_value.order.assert_called_once_with("id", desc=True)

class TestPublicKeyGuard:
    @staticmethod
    def _jwt(role):
        import base64, json as _json
        enc = lambda d: base64.urlsafe_b64encode(_json.dumps(d).encode()).rstrip(b"=").decode()
        return f"{enc({'alg': 'HS256'})}.{enc({'role': role, 'iss': 'supabase'})}.sig"

    def test_detects_public_keys(self):
        from src.database import is_public_key
        assert is_public_key("sb_publishable_abc")
        assert is_public_key(self._jwt("anon"))

    def test_accepts_secret_keys(self):
        from src.database import is_public_key
        assert not is_public_key("sb_secret_abc")
        assert not is_public_key(self._jwt("service_role"))
        assert not is_public_key("fake-key")
        assert not is_public_key("a.!!!.c")

    def test_client_refuses_anon_key(self):
        from src.database import DatabaseClient
        with pytest.raises(ValueError, match="secret key"):
            DatabaseClient(url="https://fake.supabase.co", key=self._jwt("anon"))


class TestNewsletterIssues:
    def test_get(self, db):
        chain = db.client.table.return_value.select.return_value.eq.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[{"email_key": "<e@x>", "kind": "essay"}])
        assert db.get_newsletter_issue("<e@x>")["kind"] == "essay"
        db.client.table.assert_called_with("newsletter_issues")
        db.client.table.return_value.select.return_value.eq.assert_called_once_with("email_key", "<e@x>")

    def test_get_missing(self, db):
        chain = db.client.table.return_value.select.return_value.eq.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[])
        assert db.get_newsletter_issue("<e@x>") is None

    def test_save_upserts_on_the_key(self, db):
        db.save_newsletter_issue({"email_key": "<e@x>", "kind": "digest"})
        db.client.table.return_value.upsert.assert_called_once_with(
            {"email_key": "<e@x>", "kind": "digest"}, on_conflict="email_key",
        )

    def test_update_and_delete(self, db):
        db.update_newsletter_issue("<e@x>", {"header_sent": True})
        fields = db.client.table.return_value.update.call_args.args[0]
        assert fields["header_sent"] is True and "updated_at" in fields
        db.delete_newsletter_issue("<e@x>")
        db.client.table.return_value.delete.return_value.eq.assert_called_once_with("email_key", "<e@x>")

    def test_errors_propagate(self, db):
        db.client.table.return_value.upsert.return_value.execute.side_effect = RuntimeError("down")
        with pytest.raises(RuntimeError):
            db.save_newsletter_issue({"email_key": "k", "kind": "digest"})
