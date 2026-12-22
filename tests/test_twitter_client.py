"""Tests for TwitterClient (xdk-based)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

import pytest

from src.twitter_client import TwitterClient


def _make_mock_xdk_client():
    """Create a mock XDK client with get_me pre-configured."""
    mock_client = MagicMock()
    mock_client.users.get_me.return_value = SimpleNamespace(
        data={"id": "self_user_id"}
    )
    # No user resolves on X unless a test says so.
    mock_client.users.get_by_ids.return_value = SimpleNamespace(data=[])
    mock_client.users.get_by_usernames.return_value = SimpleNamespace(data=[])
    return mock_client


@pytest.fixture
def twitter_client():
    """TwitterClient with mocked XDK client."""
    with patch("src.twitter_client.XdkClient", return_value=_make_mock_xdk_client()):
        with patch("src.twitter_client.OAuth1"):
            tc = TwitterClient(
                api_key="k",
                api_secret="s",
                access_token="at",
                access_secret="as",
                bearer_token="bt",
            )
    return tc


def _make_tweet(
    item_id=1,
    text="hello",
    author_id="100",
    created_at=None,
    public_metrics=None,
    referenced_tweets=None,
    entities=None,
    conversation_id=None,
):
    """Create a tweet dict matching XDK response format."""
    return {
        "id": str(item_id),
        "text": text,
        "author_id": str(author_id),
        "created_at": created_at,
        "public_metrics": public_metrics or {},
        "referenced_tweets": referenced_tweets,
        "entities": entities,
        "conversation_id": conversation_id,
    }


def _make_user(user_id="100", username="testuser", name="Test User"):
    """Create a user dict matching XDK response format."""
    return {"id": str(user_id), "username": username, "name": name}


def _make_page(data=None, includes=None, meta=None):
    """Create a mock XDK response page."""
    return SimpleNamespace(
        data=data,
        includes=includes,
        meta=SimpleNamespace(**(meta or {})),
    )


# --- _normalize_tweet ---

class TestNormalizeTweet:
    def test_basic_field_mapping(self, twitter_client):
        tweet = _make_tweet(
            item_id=42,
            text="Test tweet",
            author_id="100",
            created_at="2025-01-15T10:00:00+00:00",
            public_metrics={"like_count": 10, "retweet_count": 5, "reply_count": 2, "impression_count": 1000},
        )
        author = _make_user(user_id="100", username="alice", name="Alice")

        result = twitter_client._normalize_tweet(tweet, author)

        assert result["item_id"] == "42"
        assert result["author_username"] == "alice"
        assert result["author_name"] == "Alice"
        assert result["text"] == "Test tweet"
        assert result["created_at"] == "2025-01-15T10:00:00+00:00"
        assert result["is_retweet"] is False
        assert result["metrics"]["likes"] == 10
        assert result["metrics"]["retweets"] == 5
        assert result["metrics"]["replies"] == 2
        assert result["metrics"]["views"] == 1000
        assert result["url"] == "https://twitter.com/alice/status/42"

    def test_retweet_detection(self, twitter_client):
        tweet = _make_tweet(
            referenced_tweets=[{"type": "retweeted", "id": "999"}],
        )
        author = _make_user()

        result = twitter_client._normalize_tweet(tweet, author)
        assert result["is_retweet"] is True

    def test_non_retweet_reference(self, twitter_client):
        tweet = _make_tweet(
            referenced_tweets=[{"type": "quoted", "id": "999"}],
        )
        author = _make_user()

        result = twitter_client._normalize_tweet(tweet, author)
        assert result["is_retweet"] is False

    def test_no_referenced_tweets(self, twitter_client):
        tweet = _make_tweet(referenced_tweets=None)
        author = _make_user()

        result = twitter_client._normalize_tweet(tweet, author)
        assert result["is_retweet"] is False

    def test_quoted_tweet_attached(self, twitter_client):
        tweet = _make_tweet(
            item_id=42,
            text="Great thread!",
            author_id="100",
            referenced_tweets=[{"type": "quoted", "id": "999"}],
        )
        author = _make_user(user_id="100", username="alice", name="Alice")
        ref_tweet = _make_tweet(item_id=999, text="Original content here", author_id="200")
        ref_author = _make_user(user_id="200", username="bob", name="Bob")
        ref_map = {"999": ref_tweet}
        users = {"100": author, "200": ref_author}

        result = twitter_client._normalize_tweet(tweet, author, ref_map, users)

        assert result["quoted_tweet"] is not None
        assert result["quoted_tweet"]["author_username"] == "bob"
        assert result["quoted_tweet"]["text"] == "Original content here"
        assert result["quoted_tweet"]["item_id"] == "999"
        assert result["is_retweet"] is False

    def test_retweeted_tweet_attached(self, twitter_client):
        tweet = _make_tweet(
            item_id=42,
            text="RT @bob: Original content",
            author_id="100",
            referenced_tweets=[{"type": "retweeted", "id": "999"}],
        )
        author = _make_user(user_id="100", username="alice", name="Alice")
        ref_tweet = _make_tweet(item_id=999, text="Original content", author_id="200")
        ref_author = _make_user(user_id="200", username="bob", name="Bob")
        ref_map = {"999": ref_tweet}
        users = {"100": author, "200": ref_author}

        result = twitter_client._normalize_tweet(tweet, author, ref_map, users)

        # A retweet is stored as the ORIGINAL tweet (id, author, text, url),
        # with the retweeter kept in retweeted_by. quoted_tweet is reserved
        # for quote tweets only.
        assert result["is_retweet"] is True
        assert result["item_id"] == "999"
        assert result["author_username"] == "bob"
        assert result["author_name"] == "Bob"
        assert result["url"] == "https://twitter.com/bob/status/999"
        assert result["text"] == "Original content"
        assert result["quoted_tweet"] is None
        assert result["retweeted_by"] == {
            "author_username": "alice", "author_name": "Alice",
            "item_id": "42", "created_at": tweet["created_at"],
        }
        assert result["raw_data"]["id"] == "999"
        assert result["raw_data"]["retweeted_by"]["author_username"] == "alice"

    def test_retweet_uses_original_metrics(self, twitter_client):
        tweet = _make_tweet(item_id=42, author_id="100",
                            referenced_tweets=[{"type": "retweeted", "id": "999"}])
        tweet["public_metrics"] = {"like_count": 0, "retweet_count": 0, "reply_count": 0, "impression_count": 0}
        ref_tweet = _make_tweet(item_id=999, author_id="200")
        ref_tweet["public_metrics"] = {"like_count": 300, "retweet_count": 40, "reply_count": 7, "impression_count": 9000}
        users = {"100": _make_user("100", "alice", "Alice"), "200": _make_user("200", "bob", "Bob")}

        result = twitter_client._normalize_tweet(tweet, users["100"], {"999": ref_tweet}, users)
        assert result["metrics"] == {"likes": 300, "retweets": 40, "replies": 7, "views": 9000}

    def test_retweet_of_quote_tweet_attaches_quoted(self, twitter_client):
        tweet = _make_tweet(item_id=42, author_id="100",
                            referenced_tweets=[{"type": "retweeted", "id": "999"}])
        original = _make_tweet(item_id=999, text="Look at this", author_id="200",
                               referenced_tweets=[{"type": "quoted", "id": "555"}])
        quoted = _make_tweet(item_id=555, text="Quoted content", author_id="300")
        users = {"100": _make_user("100", "alice", "Alice"), "200": _make_user("200", "bob", "Bob"),
                 "300": _make_user("300", "carol", "Carol")}

        result = twitter_client._normalize_tweet(tweet, users["100"], {"999": original, "555": quoted}, users)
        assert result["item_id"] == "999"
        assert result["quoted_tweet"]["item_id"] == "555"
        assert result["quoted_tweet"]["author_username"] == "carol"
        assert result["raw_data"]["referenced_tweets"] == [{"type": "quoted", "id": "555"}]

    def test_retweet_without_original_in_includes_falls_back(self, twitter_client):
        tweet = _make_tweet(item_id=42, text="RT @bob: preview", author_id="100",
                            referenced_tweets=[{"type": "retweeted", "id": "999"}])
        author = _make_user("100", "alice", "Alice")
        result = twitter_client._normalize_tweet(tweet, author, {}, {"100": author})
        assert result["item_id"] == "42"
        assert result["author_username"] == "alice"
        assert result["is_retweet"] is True
        assert result["retweeted_by"] is None

    def test_retweeted_tweet_uses_original_note_tweet(self, twitter_client):
        """Retweets of long posts should pull the original's note_tweet full text."""
        tweet = _make_tweet(
            item_id=42,
            text="RT @bob: long preview...",
            author_id="100",
            referenced_tweets=[{"type": "retweeted", "id": "999"}],
        )
        author = _make_user(user_id="100", username="alice", name="Alice")
        ref_tweet = _make_tweet(item_id=999, text="short preview", author_id="200")
        ref_tweet["note_tweet"] = {"text": "Full long-form original content."}
        ref_author = _make_user(user_id="200", username="bob", name="Bob")

        result = twitter_client._normalize_tweet(
            tweet, author, {"999": ref_tweet}, {"100": author, "200": ref_author}
        )

        assert result["text"] == "Full long-form original content."

    def test_referenced_tweet_not_in_includes(self, twitter_client):
        tweet = _make_tweet(
            item_id=42,
            text="Quote tweet",
            author_id="100",
            referenced_tweets=[{"type": "quoted", "id": "999"}],
        )
        author = _make_user(user_id="100", username="alice", name="Alice")

        result = twitter_client._normalize_tweet(tweet, author, {}, {})

        assert result["quoted_tweet"] is None

    def test_no_ref_map_defaults_none(self, twitter_client):
        tweet = _make_tweet(
            item_id=42,
            text="Normal tweet",
            author_id="100",
        )
        author = _make_user(user_id="100", username="alice", name="Alice")

        result = twitter_client._normalize_tweet(tweet, author)

        assert result["quoted_tweet"] is None

    def test_missing_metrics_default_zero(self, twitter_client):
        tweet = _make_tweet(public_metrics=None)
        author = _make_user()

        result = twitter_client._normalize_tweet(tweet, author)
        assert result["metrics"]["likes"] == 0
        assert result["metrics"]["retweets"] == 0

    def test_none_created_at(self, twitter_client):
        tweet = _make_tweet(created_at=None)
        author = _make_user()

        result = twitter_client._normalize_tweet(tweet, author)
        assert result["created_at"] is None


# --- get_tweet_url ---

class TestGetTweetUrl:
    def test_url_generation(self):
        url = TwitterClient.get_tweet_url("12345", "vitalik")
        assert url == "https://twitter.com/vitalik/status/12345"


# --- fetch_timeline ---

class TestFetchTimeline:
    def test_empty_response(self, twitter_client):
        twitter_client._fetch_timeline_with_retry = MagicMock(
            return_value=iter([_make_page(data=None)])
        )

        result = twitter_client.fetch_timeline(max_results=5)
        assert result == []

    def test_no_data_in_response(self, twitter_client):
        twitter_client._fetch_timeline_with_retry = MagicMock(
            return_value=iter([_make_page(data=None)])
        )

        result = twitter_client.fetch_timeline(max_results=5)
        assert result == []

    def test_single_page(self, twitter_client):
        tweet = _make_tweet(
            item_id=1, text="hello", author_id="100",
            created_at="2025-01-15T10:00:00+00:00",
        )
        user = _make_user(user_id="100", username="alice", name="Alice")

        page = _make_page(
            data=[tweet],
            includes={"users": [user]},
            meta={"result_count": 1},
        )
        twitter_client._fetch_timeline_with_retry = MagicMock(
            return_value=iter([page])
        )

        result = twitter_client.fetch_timeline(max_results=5)

        assert len(result) == 1
        assert result[0]["item_id"] == "1"
        assert result[0]["author_username"] == "alice"
        assert result[0]["quoted_tweet"] is None

    def test_single_page_with_quoted_tweet(self, twitter_client):
        tweet = _make_tweet(
            item_id=1, text="Great!", author_id="100",
            created_at="2025-01-15T10:00:00+00:00",
            referenced_tweets=[{"type": "quoted", "id": "50"}],
        )
        ref_tweet = _make_tweet(item_id=50, text="Original post", author_id="200")
        user = _make_user(user_id="100", username="alice", name="Alice")
        ref_user = _make_user(user_id="200", username="bob", name="Bob")

        page = _make_page(
            data=[tweet],
            includes={"users": [user, ref_user], "tweets": [ref_tweet]},
            meta={"result_count": 1},
        )
        twitter_client._fetch_timeline_with_retry = MagicMock(
            return_value=iter([page])
        )

        result = twitter_client.fetch_timeline(max_results=5)

        assert len(result) == 1
        assert result[0]["quoted_tweet"] is not None
        assert result[0]["quoted_tweet"]["author_username"] == "bob"
        assert result[0]["quoted_tweet"]["text"] == "Original post"

    def test_pagination(self, twitter_client):
        tweet1 = _make_tweet(
            item_id=1, text="first", author_id="100",
            created_at="2025-01-15T10:00:00+00:00",
        )
        tweet2 = _make_tweet(
            item_id=2, text="second", author_id="100",
            created_at="2025-01-15T10:00:00+00:00",
        )
        user = _make_user(user_id="100", username="alice", name="Alice")

        page1 = _make_page(
            data=[tweet1],
            includes={"users": [user]},
            meta={"result_count": 1, "next_token": "page2"},
        )
        page2 = _make_page(
            data=[tweet2],
            includes={"users": [user]},
            meta={"result_count": 1},
        )

        twitter_client._fetch_timeline_with_retry = MagicMock(
            return_value=iter([page1, page2])
        )

        result = twitter_client.fetch_timeline(max_results=5)

        assert len(result) == 2
        assert result[0]["item_id"] == "1"
        assert result[1]["item_id"] == "2"


class TestTimelinePageSize:
    """X bills every post a page returns, so later pages ask only for what is still needed."""

    @staticmethod
    def _pages(twitter_client, pages):
        calls = []

        def get_timeline(**kw):
            calls.append(kw)
            # Like the XDK: a generator that would keep paginating.
            def gen():
                yield pages[len(calls) - 1]
                raise AssertionError("fetch_timeline must not advance the XDK paginator")
            return gen()

        twitter_client.client.users.get_timeline = MagicMock(side_effect=get_timeline)
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        return calls

    @staticmethod
    def _tweets(ids):
        return [_make_tweet(i, author_id="100", created_at="2025-01-15T10:00:00+00:00") for i in ids]

    def test_second_page_asks_only_for_the_rest(self, twitter_client):
        calls = self._pages(twitter_client, [
            _make_page(data=self._tweets(range(1, 61)), meta={"next_token": "t2"}),
            _make_page(data=self._tweets(range(61, 101)), meta={"next_token": "t3"}),
        ])

        out = twitter_client.fetch_timeline(max_results=100)

        assert len(out) == 100
        assert [c["max_results"] for c in calls] == [100, 40]
        assert [c["pagination_token"] for c in calls] == [None, "t2"]

    @pytest.mark.parametrize("cap", [0, -3])
    def test_no_request_without_a_positive_cap(self, twitter_client, cap):
        calls = self._pages(twitter_client, [])

        assert twitter_client.fetch_timeline(max_results=cap) == []
        assert calls == []

    def test_stops_without_next_token(self, twitter_client):
        calls = self._pages(twitter_client, [_make_page(data=self._tweets([1, 2]), meta={})])

        assert len(twitter_client.fetch_timeline(max_results=100)) == 2
        assert len(calls) == 1

    def test_dict_meta_next_token(self, twitter_client):
        calls = self._pages(twitter_client, [
            SimpleNamespace(data=self._tweets([1]), includes=None, meta={"next_token": "t2"}),
            SimpleNamespace(data=self._tweets([2]), includes=None, meta={}),
        ])

        assert len(twitter_client.fetch_timeline(max_results=5)) == 2
        assert [c["max_results"] for c in calls] == [5, 4]

    def test_retry_repeats_only_the_failed_page(self, twitter_client, monkeypatch):
        monkeypatch.setattr("src.twitter_client.time.sleep", lambda s: None)
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        page1 = _make_page(data=self._tweets([1]), meta={"next_token": "t2"})
        page2 = _make_page(data=self._tweets([2]), meta={})
        calls = []

        def get_timeline(**kw):
            calls.append(kw["pagination_token"])
            if len(calls) == 2:
                raise requests.exceptions.ConnectionError("blip")
            return iter([page1 if kw["pagination_token"] is None else page2])

        twitter_client.client.users.get_timeline = MagicMock(side_effect=get_timeline)

        out = twitter_client.fetch_timeline(max_results=5)

        assert [t["item_id"] for t in out] == ["1", "2"]
        assert calls == [None, "t2", "t2"]


# --- fetch_tweet ---

class TestFetchTweet:
    def test_returns_normalized_tweet(self, twitter_client):
        tweet = _make_tweet(
            item_id=42, text="Hello world", author_id="100",
            created_at="2025-01-15T10:00:00+00:00",
        )
        user = _make_user(user_id="100", username="alice", name="Alice")

        mock_resp = SimpleNamespace(
            data=tweet,
            includes={"users": [user]},
        )
        twitter_client.client.posts.get_by_id = MagicMock(return_value=mock_resp)

        result = twitter_client.fetch_tweet("42")

        assert result is not None
        assert result["item_id"] == "42"
        assert result["author_username"] == "alice"
        assert result["text"] == "Hello world"
        assert result["url"] == "https://twitter.com/alice/status/42"

    def test_returns_none_when_no_data(self, twitter_client):
        mock_resp = SimpleNamespace(data=None, includes=None)
        twitter_client.client.posts.get_by_id = MagicMock(return_value=mock_resp)

        result = twitter_client.fetch_tweet("999")
        assert result is None

    def test_returns_none_when_response_is_none(self, twitter_client):
        twitter_client.client.posts.get_by_id = MagicMock(return_value=None)

        result = twitter_client.fetch_tweet("999")
        assert result is None

    def test_returns_none_when_no_author(self, twitter_client):
        tweet = _make_tweet(item_id=42, author_id="999")
        user = _make_user(user_id="100", username="alice", name="Alice")

        mock_resp = SimpleNamespace(
            data=tweet,
            includes={"users": [user]},
        )
        twitter_client.client.posts.get_by_id = MagicMock(return_value=mock_resp)

        result = twitter_client.fetch_tweet("42")
        assert result is None

    def test_skips_tweet_without_author(self, twitter_client):
        tweet = _make_tweet(
            item_id=1, text="hello", author_id="999",
            created_at="2025-01-15T10:00:00+00:00",
        )
        user = _make_user(user_id="100", username="alice", name="Alice")

        page = _make_page(
            data=[tweet],
            includes={"users": [user]},
            meta={"result_count": 1},
        )
        twitter_client._fetch_timeline_with_retry = MagicMock(
            return_value=iter([page])
        )

        result = twitter_client.fetch_timeline(max_results=5)
        assert result == []


# --- fetch_thread ---

class TestFetchThread:
    def _make_normalized_tweet(self, item_id, text="hello", author="alice", replied_to_id=None):
        """Create a normalized tweet dict with optional replied_to reference."""
        ref_tweets = None
        if replied_to_id:
            ref_tweets = [{"type": "replied_to", "id": str(replied_to_id)}]
        return {
            "item_id": str(item_id),
            "author_username": author,
            "author_name": author.title(),
            "text": text,
            "created_at": "2025-01-15T10:00:00+00:00",
            "is_retweet": False,
            "quoted_tweet": None,
            "metrics": {"likes": 0, "retweets": 0, "replies": 0, "views": 0},
            "url": f"https://twitter.com/{author}/status/{item_id}",
            "raw_data": {
                "id": str(item_id),
                "text": text,
                "author_id": "100",
                "created_at": "2025-01-15T10:00:00+00:00",
                "entities": None,
                "conversation_id": None,
                "referenced_tweets": ref_tweets,
            },
        }

    def test_walks_reply_chain_chronological(self, twitter_client):
        """Thread of 3 tweets should be returned oldest-first."""
        tweet3 = self._make_normalized_tweet(3, "third", replied_to_id=2)
        tweet2 = self._make_normalized_tweet(2, "second", replied_to_id=1)
        tweet1 = self._make_normalized_tweet(1, "first")

        twitter_client.fetch_tweet = MagicMock(side_effect=[tweet3, tweet2, tweet1])

        result = twitter_client.fetch_thread("3")

        assert result is not None
        assert len(result) == 3
        assert result[0]["item_id"] == "1"
        assert result[1]["item_id"] == "2"
        assert result[2]["item_id"] == "3"

    def test_stops_at_root(self, twitter_client):
        """Should stop when reaching a tweet with no replied_to."""
        tweet2 = self._make_normalized_tweet(2, "reply", replied_to_id=1)
        tweet1 = self._make_normalized_tweet(1, "root")

        twitter_client.fetch_tweet = MagicMock(side_effect=[tweet2, tweet1])

        result = twitter_client.fetch_thread("2")

        assert result is not None
        assert len(result) == 2
        assert result[0]["item_id"] == "1"
        assert result[1]["item_id"] == "2"

    def test_returns_none_when_start_not_found(self, twitter_client):
        """Should return None if starting tweet doesn't exist."""
        twitter_client.fetch_tweet = MagicMock(return_value=None)

        result = twitter_client.fetch_thread("999")

        assert result is None

    def test_single_tweet_thread(self, twitter_client):
        """A single tweet with no replied_to should return a list of one."""
        tweet = self._make_normalized_tweet(1, "solo tweet")
        twitter_client.fetch_tweet = MagicMock(return_value=tweet)

        result = twitter_client.fetch_thread("1")

        assert result is not None
        assert len(result) == 1
        assert result[0]["item_id"] == "1"

    def test_stops_at_max_tweets(self, twitter_client):
        """Should respect the max_tweets safety cap."""
        def make_tweet_with_parent(item_id_str, fill_quotes=True):
            tid = int(item_id_str)
            if tid > 1:
                return self._make_normalized_tweet(tid, f"tweet {tid}", replied_to_id=tid - 1)
            return self._make_normalized_tweet(tid, f"tweet {tid}")

        twitter_client.fetch_tweet = MagicMock(side_effect=make_tweet_with_parent)

        result = twitter_client.fetch_thread("100", max_tweets=5)

        assert result is not None
        assert len(result) == 5


class TestReplyParents:
    def test_reply_to_attached_from_includes(self, twitter_client):
        tweet = _make_tweet(
            item_id=42, text="@bob agreed", author_id="100",
            referenced_tweets=[{"type": "replied_to", "id": "7"}],
        )
        author = _make_user(user_id="100", username="alice", name="Alice")
        parent = _make_tweet(item_id=7, text="Proposal: do X", author_id="200")
        users = {"100": author, "200": _make_user(user_id="200", username="bob", name="Bob")}

        result = twitter_client._normalize_tweet(tweet, author, {"7": parent}, users)

        assert result["reply_to"] == {
            "author_username": "bob", "author_name": "Bob",
            "text": "Proposal: do X", "item_id": "7",
        }
        assert result["raw_data"]["reply_to"]["item_id"] == "7"
        assert result["raw_data"]["referenced_tweets"] == [{"type": "replied_to", "id": "7"}]

    def test_reply_to_none_when_parent_not_included(self, twitter_client):
        tweet = _make_tweet(
            item_id=42, author_id="100",
            referenced_tweets=[{"type": "replied_to", "id": "7"}],
        )
        author = _make_user(user_id="100", username="alice", name="Alice")
        result = twitter_client._normalize_tweet(tweet, author, {}, {"100": author})
        assert result["reply_to"] is None
        # the id is still there for the chain walk
        assert result["raw_data"]["referenced_tweets"][0]["id"] == "7"

    def test_fetch_tweets_batches_and_normalizes(self, twitter_client):
        users = [_make_user(user_id="200", username="bob", name="Bob")]
        resp = SimpleNamespace(
            data=[_make_tweet(item_id=7, text="root", author_id="200"),
                  _make_tweet(item_id=8, text="also", author_id="200")],
            includes={"users": users},
        )
        twitter_client.client.posts.get_by_ids = MagicMock(return_value=resp)

        out = twitter_client.fetch_tweets(["7", "8", "7", "9"])

        call = twitter_client.client.posts.get_by_ids.call_args[1]
        assert call["ids"] == ["7", "8", "9"]
        assert "referenced_tweets.id" in call["expansions"]
        assert {t["item_id"] for t in out} == {"7", "8"}  # 9 missing → absent
        assert out[0]["author_username"] == "bob"

    def test_fetch_tweets_chunks_by_100(self, twitter_client):
        twitter_client.client.posts.get_by_ids = MagicMock(
            return_value=SimpleNamespace(data=None, includes=None)
        )
        twitter_client.fetch_tweets([str(i) for i in range(150)])
        sizes = [len(c[1]["ids"]) for c in twitter_client.client.posts.get_by_ids.call_args_list]
        assert sizes == [100, 50]

    def test_fetch_tweets_empty(self, twitter_client):
        twitter_client.client.posts.get_by_ids = MagicMock()
        assert twitter_client.fetch_tweets([]) == []
        twitter_client.client.posts.get_by_ids.assert_not_called()


# --- author cache (X bills every user a response carries) ---


class FakeUserStore:
    def __init__(self, users=None, fail_reads=False):
        self.users = {u["id"]: u for u in (users or [])}
        self.saved = []
        self.fail_reads = fail_reads
        self.max_age_days = None

    def get_x_users(self, ids, max_age_days=30):
        if self.fail_reads:
            raise RuntimeError("db down")
        self.max_age_days = max_age_days
        return {i: self.users[i] for i in ids if i in self.users}

    def get_x_users_by_username(self, names, max_age_days=30):
        if self.fail_reads:
            raise RuntimeError("db down")
        by_name = {u["username"].lower(): u for u in self.users.values()}
        return {n: by_name[n] for n in names if n in by_name}

    def save_x_users(self, users, overwrite=True):
        self.saved += users
        for u in users:
            if overwrite or u["id"] not in self.users:
                self.users[u["id"]] = u


def _resp(data, includes=None):
    return SimpleNamespace(data=data, includes=includes)


class TestAuthorCache:
    def test_requests_carry_no_user_expansions(self, twitter_client):
        twitter_client.client.posts.get_by_ids.return_value = _resp(None)
        twitter_client.fetch_tweets(["1"])
        call = twitter_client.client.posts.get_by_ids.call_args[1]
        assert call["expansions"] == ["referenced_tweets.id"]
        assert "user_fields" not in call

    def test_cached_authors_need_no_lookup(self, twitter_client):
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        twitter_client.client.posts.get_by_ids.return_value = _resp([_make_tweet(1, author_id="100")])

        out = twitter_client.fetch_tweets(["1"])

        assert out[0]["author_username"] == "alice"
        twitter_client.client.users.get_by_ids.assert_not_called()
        assert twitter_client.user_store.max_age_days == 30

    def test_missing_authors_batched_saved_and_remembered(self, twitter_client):
        store = FakeUserStore([_make_user("100", "alice", "Alice")])
        twitter_client.user_store = store
        quoted = _make_tweet(50, text="orig", author_id="300")
        tweets = [
            _make_tweet(1, author_id="100"),
            _make_tweet(2, author_id="200", referenced_tweets=[{"type": "quoted", "id": "50"}]),
        ]
        twitter_client.client.posts.get_by_ids.return_value = _resp(tweets, {"tweets": [quoted]})
        twitter_client.client.users.get_by_ids.return_value = _resp(
            [{"id": "200", "username": "bob", "name": "Bob", "profile_image_url": "x"},
             {"id": "300", "username": "carol", "name": "Carol"}]
        )

        out = {t["item_id"]: t for t in twitter_client.fetch_tweets(["1", "2"])}

        lookup = twitter_client.client.users.get_by_ids.call_args[1]
        assert sorted(lookup["ids"]) == ["200", "300"]  # one call, uncached only
        assert lookup["user_fields"] == ["username", "name"]
        assert out["2"]["author_username"] == "bob"
        assert out["2"]["quoted_tweet"]["author_username"] == "carol"
        assert {u["id"] for u in store.saved} == {"200", "300"}
        assert store.saved[0] == {"id": "200", "username": "bob", "name": "Bob"}

        # same authors again: memory, no store read needed, no X lookup
        store.fail_reads = True
        twitter_client.fetch_tweets(["1", "2"])
        assert twitter_client.client.users.get_by_ids.call_count == 1

    def test_store_read_failure_falls_back_to_x(self, twitter_client):
        twitter_client.user_store = FakeUserStore(fail_reads=True)
        twitter_client.client.posts.get_by_ids.return_value = _resp([_make_tweet(1, author_id="200")])
        twitter_client.client.users.get_by_ids.return_value = _resp([_make_user("200", "bob", "Bob")])

        out = twitter_client.fetch_tweets(["1"])

        assert out[0]["author_username"] == "bob"

    def test_unresolvable_author_skips_tweet(self, twitter_client):
        twitter_client.client.posts.get_by_ids.return_value = _resp([_make_tweet(1, author_id="999")])
        assert twitter_client.fetch_tweets(["1"]) == []

    def test_lookup_chunks_by_100(self, twitter_client):
        twitter_client._resolve_users([str(i) for i in range(1, 151)])
        sizes = [len(c[1]["ids"]) for c in twitter_client.client.users.get_by_ids.call_args_list]
        assert sizes == [100, 50]


class TestStarredAuthorIds:
    def _page(self, user_id="100"):
        return _make_page(data=[_make_tweet(1, author_id=user_id)])

    def test_cached_handle_needs_no_lookup(self, twitter_client):
        twitter_client.user_store = FakeUserStore([_make_user("100", "Alice", "Alice")])
        twitter_client._get_user_tweets_with_retry = MagicMock(return_value=iter([self._page()]))

        out = twitter_client.fetch_user_tweets(["alice"])

        assert [t["author_username"] for t in out] == ["Alice"]
        twitter_client.client.users.get_by_usernames.assert_not_called()
        twitter_client.client.users.get_by_ids.assert_not_called()
        assert twitter_client._get_user_tweets_with_retry.call_args[1]["user_id"] == "100"

    def test_uncached_handles_resolved_in_one_call_and_saved(self, twitter_client):
        store = FakeUserStore([_make_user("100", "alice", "Alice")])
        twitter_client.user_store = store
        twitter_client.client.users.get_by_usernames.return_value = _resp([_make_user("200", "Bob", "Bob")])
        twitter_client._get_user_tweets_with_retry = MagicMock(
            side_effect=lambda **kw: iter([self._page(kw["user_id"])])
        )

        out = twitter_client.fetch_user_tweets(["alice", "@bob", "ghost"])

        call = twitter_client.client.users.get_by_usernames.call_args[1]
        assert call["usernames"] == ["bob", "ghost"]
        assert [u["id"] for u in store.saved] == ["200"]
        assert sorted(t["author_username"] for t in out) == ["Bob", "alice"]  # ghost skipped

    def test_respects_max_per_user(self, twitter_client):
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        page = _make_page(data=[_make_tweet(i, author_id="100") for i in range(1, 8)])
        twitter_client._get_user_tweets_with_retry = MagicMock(return_value=iter([page]))
        assert len(twitter_client.fetch_user_tweets(["alice"], max_per_user=5)) == 5


class TestAuthorCacheReviewFixes:
    def test_sliced_page_skips_authors_of_dropped_posts(self, twitter_client):
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        kept = _make_tweet(1, author_id="100", referenced_tweets=[{"type": "retweeted", "id": "10"}])
        dropped = _make_tweet(2, author_id="100", referenced_tweets=[{"type": "quoted", "id": "20"}])
        original = _make_tweet(10, author_id="200", referenced_tweets=[{"type": "quoted", "id": "11"}])
        nested = _make_tweet(11, author_id="300")
        other = _make_tweet(20, author_id="900")
        page = _make_page(data=[kept, dropped], includes={"tweets": [original, nested, other]})
        twitter_client._get_user_tweets_with_retry = MagicMock(return_value=iter([page]))
        twitter_client.client.users.get_by_ids.return_value = _resp(
            [_make_user("200", "bob", "Bob"), _make_user("300", "carol", "Carol")]
        )

        out = twitter_client.fetch_user_tweets(["alice"], max_per_user=1)

        assert sorted(twitter_client.client.users.get_by_ids.call_args[1]["ids"]) == ["200", "300"]
        assert out[0]["author_username"] == "bob"
        assert out[0]["quoted_tweet"]["author_username"] == "carol"

    def test_transport_error_resolving_handles_keeps_cached_authors(self, twitter_client, monkeypatch):
        monkeypatch.setattr("src.twitter_client.time.sleep", lambda s: None)
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        twitter_client.client.users.get_by_usernames.side_effect = requests.exceptions.ConnectionError("down")
        twitter_client._get_user_tweets_with_retry = MagicMock(
            side_effect=lambda **kw: iter([_make_page(data=[_make_tweet(1, author_id=kw["user_id"])])])
        )

        out = twitter_client.fetch_user_tweets(["alice", "bob"])

        assert [t["author_username"] for t in out] == ["alice"]
        assert twitter_client.client.users.get_by_usernames.call_count == 3  # retried

    def test_transport_error_on_author_lookup_isolated_per_starred_author(self, twitter_client, monkeypatch):
        monkeypatch.setattr("src.twitter_client.time.sleep", lambda s: None)
        twitter_client.user_store = FakeUserStore(
            [_make_user("100", "alice", "Alice"), _make_user("101", "dan", "Dan")]
        )
        pages = {
            "100": _make_page(data=[_make_tweet(1, author_id="100", referenced_tweets=[{"type": "retweeted", "id": "10"}])],
                              includes={"tweets": [_make_tweet(10, author_id="555")]}),
            "101": _make_page(data=[_make_tweet(2, author_id="101")]),
        }
        twitter_client._get_user_tweets_with_retry = MagicMock(side_effect=lambda **kw: iter([pages[kw["user_id"]]]))
        twitter_client.client.users.get_by_ids.side_effect = requests.exceptions.Timeout("slow")

        out = twitter_client.fetch_user_tweets(["alice", "dan"])

        # alice's retweet falls back to the retweet itself (original's author unresolved)
        assert [(t["item_id"], t["author_username"]) for t in out] == [("1", "alice"), ("2", "dan")]
        assert out[0]["retweeted_by"] is None

    def test_partial_lookup_failure_keeps_other_chunks(self, twitter_client, monkeypatch):
        monkeypatch.setattr("src.twitter_client.time.sleep", lambda s: None)
        ok = _resp([_make_user("1", "first", "First")])

        def lookup(ids, user_fields):
            if "150" in ids:
                raise requests.exceptions.ConnectionError("down")
            return ok

        twitter_client.client.users.get_by_ids.side_effect = lookup
        users = twitter_client._resolve_users([str(i) for i in range(1, 151)])
        assert set(users) == {"1"}

    def test_lookup_failure_never_raises(self, twitter_client, monkeypatch):
        monkeypatch.setattr("src.twitter_client.time.sleep", lambda s: None)
        twitter_client.client.users.get_by_ids.side_effect = requests.exceptions.Timeout("slow")
        assert twitter_client._resolve_users(["1"]) == {}

    def test_failed_quote_author_lookup_keeps_cached_main_post_and_pages(self, twitter_client, monkeypatch):
        monkeypatch.setattr("src.twitter_client.time.sleep", lambda s: None)
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        page1 = _make_page(data=[_make_tweet(1, author_id="100")])
        page2 = _make_page(
            data=[_make_tweet(2, author_id="100", referenced_tweets=[{"type": "quoted", "id": "50"}])],
            includes={"tweets": [_make_tweet(50, text="q", author_id="777")]},
        )
        twitter_client._fetch_timeline_with_retry = MagicMock(return_value=iter([page1, page2]))
        twitter_client.client.users.get_by_ids.side_effect = requests.exceptions.Timeout("slow")

        out = twitter_client.fetch_timeline(max_results=10)

        assert [t["item_id"] for t in out] == ["1", "2"]
        assert out[1]["quoted_tweet"]["author_username"] == "unknown"

    def test_memory_cache_expires(self, twitter_client, monkeypatch):
        clock = [1_000_000.0]
        monkeypatch.setattr("src.twitter_client.time.monotonic", lambda: clock[0])
        twitter_client.client.users.get_by_ids.return_value = _resp([_make_user("1", "old", "Old")])
        assert twitter_client._resolve_users(["1"])["1"]["username"] == "old"

        twitter_client.client.users.get_by_ids.return_value = _resp([_make_user("1", "new", "New")])
        clock[0] += 29 * 86400
        assert twitter_client._resolve_users(["1"])["1"]["username"] == "old"
        clock[0] += 2 * 86400
        assert twitter_client._resolve_users(["1"])["1"]["username"] == "new"

    def test_starred_row_does_not_override_fresher_memory(self, twitter_client):
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Old Name")])
        twitter_client._remember([{"id": "100", "username": "alice", "name": "New Name"}])
        twitter_client._get_user_tweets_with_retry = MagicMock(
            return_value=iter([_make_page(data=[_make_tweet(1, author_id="100")])])
        )
        out = twitter_client.fetch_user_tweets(["alice"])
        assert out[0]["author_name"] == "New Name"

    def test_handle_lookup_uses_ttl(self, twitter_client):
        store = FakeUserStore([_make_user("100", "alice", "Alice")])
        store.get_x_users_by_username = MagicMock(return_value={})
        twitter_client.user_store = store
        twitter_client.user_cache_days = 7
        twitter_client.fetch_user_tweets(["alice"])
        assert store.get_x_users_by_username.call_args[1] == {"max_age_days": 7}


class TestRenderedAuthorsOnly:
    def test_does_not_walk_past_previews(self, twitter_client):
        # 1 quotes 50, which itself quotes 60: only 50's author is rendered.
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        twitter_client.client.posts.get_by_ids.return_value = _resp(
            [_make_tweet(1, author_id="100", referenced_tweets=[{"type": "quoted", "id": "50"}])],
            {"tweets": [
                _make_tweet(50, author_id="200", referenced_tweets=[{"type": "quoted", "id": "60"}]),
                _make_tweet(60, author_id="300"),
            ]},
        )
        twitter_client.client.users.get_by_ids.return_value = _resp([_make_user("200", "bob", "Bob")])

        out = twitter_client.fetch_tweets(["1"])

        assert twitter_client.client.users.get_by_ids.call_args[1]["ids"] == ["200"]
        assert out[0]["quoted_tweet"]["author_username"] == "bob"

    def test_retweet_original_previews_included(self, twitter_client):
        twitter_client.user_store = FakeUserStore([_make_user("100", "alice", "Alice")])
        twitter_client.client.posts.get_by_ids.return_value = _resp(
            [_make_tweet(1, author_id="100", referenced_tweets=[{"type": "retweeted", "id": "10"}])],
            {"tweets": [
                _make_tweet(10, author_id="200", referenced_tweets=[
                    {"type": "quoted", "id": "11"}, {"type": "replied_to", "id": "12"}]),
                _make_tweet(11, author_id="300"),
                _make_tweet(12, author_id="400"),
            ]},
        )
        twitter_client.fetch_tweets(["1"])
        assert sorted(twitter_client.client.users.get_by_ids.call_args[1]["ids"]) == ["200", "300", "400"]

    def test_malformed_references_are_ignored(self, twitter_client):
        twitter_client.user_store = FakeUserStore(
            [_make_user("100", "alice", "Alice"), _make_user("200", "bob", "Bob")]
        )
        twitter_client.client.posts.get_by_ids.return_value = _resp(
            [_make_tweet(1, author_id="100", referenced_tweets=[
                {"type": "quoted"}, {"id": "9"}, "junk", {"type": "replied_to", "id": 50}])],
            {"tweets": [_make_tweet(50, author_id="200", referenced_tweets=[{"type": "quoted"}])]},
        )

        out = twitter_client.fetch_tweets(["1"])

        assert out[0]["reply_to"]["author_username"] == "bob"
        assert out[0]["raw_data"]["referenced_tweets"] == [{"type": "replied_to", "id": "50"}]


# --- handles the posts already carry (no paid lookup) ---


def _ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _mentions(*users):
    return {"mentions": [{"start": 0, "end": 1, "id": i, "username": u} for i, u in users]}


def _link(url):
    return {"urls": [{"expanded_url": url}]}


def _media(url):
    return {"urls": [{"expanded_url": url, "display_url": "pic.x.com/a", "media_key": "3_1"}]}


class TestFreeHandles:
    ALICE = _make_user("100", "alice", "Alice")

    def _fetch(self, tc, tweets, refs=(), store=None):
        tc.user_store = store or FakeUserStore([self.ALICE])
        tc.client.posts.get_by_ids.return_value = _resp(tweets, {"tweets": list(refs)})
        return tc.fetch_tweets([t["id"] for t in tweets])

    def _looked_up(self, tc):
        return [i for c in tc.client.users.get_by_ids.call_args_list for i in c[1]["ids"]]

    def test_retweet_original_author_from_mention(self, twitter_client):
        rt = _make_tweet(1, created_at=_ago(0), entities=_mentions(("200", "bob")),
                         referenced_tweets=[{"type": "retweeted", "id": "10"}])
        out = self._fetch(twitter_client, [rt], [_make_tweet(10, author_id="200", created_at=_ago(400))])

        assert (out[0]["item_id"], out[0]["author_username"], out[0]["author_name"]) == ("10", "bob", "@bob")
        assert out[0]["retweeted_by"]["author_name"] == "Alice"
        assert self._looked_up(twitter_client) == []
        assert twitter_client.user_store.saved == [{"id": "200", "username": "bob", "name": None}]

    def test_reply_parent_author_from_mention(self, twitter_client):
        reply = _make_tweet(1, created_at=_ago(0), entities=_mentions(("200", "bob")),
                            referenced_tweets=[{"type": "replied_to", "id": "10"}])
        out = self._fetch(twitter_client, [reply], [_make_tweet(10, author_id="200")])
        assert out[0]["reply_to"]["author_username"] == "bob"
        assert self._looked_up(twitter_client) == []

    def test_author_from_own_media_link(self, twitter_client):
        post = _make_tweet(5, author_id="200", created_at=_ago(0),
                           entities=_media("https://x.com/bob/status/5/photo/1"))
        out = self._fetch(twitter_client, [post])
        assert out[0]["url"] == "https://twitter.com/bob/status/5"
        assert self._looked_up(twitter_client) == []

    def test_link_to_another_post_does_not_name_the_author(self, twitter_client):
        post = _make_tweet(5, author_id="200", created_at=_ago(0),
                           entities=_media("https://x.com/carol/status/55/photo/1"))
        self._fetch(twitter_client, [post])
        assert self._looked_up(twitter_client) == ["200"]

    @pytest.mark.parametrize("created_at", [_ago(31), None, "junk", "2099-01-01T00:00:00"])
    def test_old_or_undated_posts_are_not_trusted(self, twitter_client, created_at):
        post = _make_tweet(5, author_id="200", created_at=created_at,
                           entities=_media("https://x.com/bob/status/5/photo/1"))
        self._fetch(twitter_client, [post])
        assert self._looked_up(twitter_client) == ["200"]

    def test_newest_post_wins(self, twitter_client):
        new = _make_tweet(2, author_id="100", created_at=_ago(0), entities=_mentions(("200", "renamed")))
        old = _make_tweet(1, author_id="200", created_at=_ago(5),
                          entities=_media("https://x.com/before/status/1/photo/1"))
        out = {t["item_id"]: t for t in self._fetch(twitter_client, [new, old])}
        assert out["1"]["author_username"] == "renamed"

    def test_cached_user_keeps_name(self, twitter_client):
        post = _make_tweet(1, author_id="100", created_at=_ago(0), entities=_mentions(("100", "other")))
        out = self._fetch(twitter_client, [post])
        assert (out[0]["author_username"], out[0]["author_name"]) == ("alice", "Alice")
        assert twitter_client.user_store.saved == []

    @pytest.mark.parametrize("entities", [
        _link("https://x.com/bob/status/5/photo/1"),    # typed, not an attachment
        _media("https://x.com/bob/status/5"),           # no attachment segment
        _media("https://x.com/bob/status/5abc/photo/1"),
        _media("https://x.com/bob/status/5/photo/1x"),
        *({"urls": [{"expanded_url": "https://x.com/bob/status/5/photo/1", "media_key": k}]}
          for k in (True, 3, {"a": 1}, "")),
    ])
    def test_only_attachment_links_name_the_author(self, twitter_client, entities):
        self._fetch(twitter_client, [_make_tweet(5, author_id="200", created_at=_ago(0), entities=entities)])
        assert self._looked_up(twitter_client) == ["200"]

    def test_confirmed_store_row_beats_remembered_handle(self, twitter_client):
        post = _make_tweet(5, author_id="200", created_at=_ago(0),
                           entities=_media("https://x.com/old/status/5/photo/1"))
        store = FakeUserStore([_make_user("200", "bob", "Bob")], fail_reads=True)
        assert self._fetch(twitter_client, [post], store=store)[0]["author_username"] == "old"

        store.fail_reads = False
        out = self._fetch(twitter_client, [post], store=store)
        assert (out[0]["author_username"], out[0]["author_name"]) == ("bob", "Bob")

    def test_remembered_handle_still_avoids_lookup(self, twitter_client):
        twitter_client._remember([{"id": "200", "username": "bob", "name": None}], confirmed=False)
        out = self._fetch(twitter_client, [_make_tweet(6, author_id="200")], store=FakeUserStore(fail_reads=True))
        assert out[0]["author_username"] == "bob"
        assert self._looked_up(twitter_client) == []

    def test_stored_row_survives_expiry_and_failed_reads(self, twitter_client):
        post = _make_tweet(5, author_id="200", created_at=_ago(0),
                           entities=_media("https://x.com/bob/status/5/photo/1"))
        for fail in (False, True):
            store = FakeUserStore([_make_user("200", "bob", "Bob")], fail_reads=fail)
            store.get_x_users = MagicMock(return_value={}, side_effect=RuntimeError("down") if fail else None)
            twitter_client._users.clear()
            out = self._fetch(twitter_client, [post], store=store)
            assert out[0]["author_username"] == "bob"
            assert store.users["200"]["name"] == "Bob"

    @pytest.mark.parametrize("entities", [
        "junk", {"mentions": 1, "urls": 1}, {"urls": [{"expanded_url": 1, "media_key": "3_1"}]},
        {"mentions": [{"id": "200", "username": 7}, {"id": ["200"], "username": "bob"},
                      {"id": "200", "username": "not a handle"}]},
    ])
    def test_badly_typed_entities_are_ignored(self, twitter_client, entities):
        posts = [_make_tweet(1, author_id="200", created_at=_ago(0), entities=entities), _make_tweet(2)]
        unused = _make_tweet(99, author_id="900", created_at=_ago(0), entities=entities)
        out = self._fetch(twitter_client, posts, [unused])
        assert [t["item_id"] for t in out] == ["2"]
        assert self._looked_up(twitter_client) == ["200"]

    def test_article_url_reader_tolerates_bad_entities(self, twitter_client):
        for urls in (1, [None, {"expanded_url": 1}]):
            tweet = {"article": {"title": "T"}, "entities": {"urls": urls}}
            assert twitter_client._extract_article(tweet)["url"] is None

    def _quote(self, url, item_id=1):
        return _make_tweet(item_id, created_at=_ago(0), entities=_link(url),
                           referenced_tweets=[{"type": "quoted", "id": "50"}])

    def test_quote_link_names_preview_but_is_not_cached(self, twitter_client):
        out = self._fetch(twitter_client, [self._quote("https://twitter.com/bob/status/50")],
                          [_make_tweet(50, author_id="200")])
        assert out[0]["quoted_tweet"]["author_username"] == "bob"
        assert out[0]["quoted_tweet"]["author_name"] == "@bob"
        assert self._looked_up(twitter_client) == []
        assert twitter_client.user_store.saved == []
        assert "200" not in twitter_client._users

    @pytest.mark.parametrize("who", ["i", "64844802"])
    def test_quote_link_without_handle_is_looked_up(self, twitter_client, who):
        self._fetch(twitter_client, [self._quote(f"https://x.com/{who}/status/50")],
                    [_make_tweet(50, author_id="200")])
        assert self._looked_up(twitter_client) == ["200"]

    def test_quote_link_never_names_a_recorded_author(self, twitter_client):
        twitter_client.client.users.get_by_ids.return_value = _resp([_make_user("200", "bob", "Bob")])
        quoted = _make_tweet(50, author_id="200")
        out = self._fetch(twitter_client, [self._quote("https://x.com/wrong/status/50"), quoted], [quoted])
        assert self._looked_up(twitter_client) == ["200"]
        assert out[0]["quoted_tweet"]["author_username"] == "bob"
        assert out[1]["author_username"] == "bob"

    def test_malformed_entities_fall_back_to_lookup(self, twitter_client):
        posts = [
            _make_tweet(1, author_id="200", created_at=_ago(0), entities={"mentions": None, "urls": ["x", {}]}),
            _make_tweet(2, author_id="200", created_at=_ago(0), entities={"mentions": [{"username": "bob"}, None]}),
        ]
        self._fetch(twitter_client, posts)
        assert self._looked_up(twitter_client) == ["200"]


def _rt_of_quote(rt_id=42, orig_id=999, quoted_id="555"):
    """A timeline page: a retweet of a quote tweet, without the quoted tweet."""
    tweet = _make_tweet(item_id=rt_id, author_id="100",
                        referenced_tweets=[{"type": "retweeted", "id": str(orig_id)}])
    original = _make_tweet(item_id=orig_id, text="Introducing it", author_id="200",
                           referenced_tweets=[{"type": "quoted", "id": quoted_id}])
    return tweet, original


class TestMissingQuotes:
    """X expands one level: a retweet's original arrives, the tweet it quotes does not."""

    def _timeline(self, twitter_client, data, includes_tweets):
        page = _make_page(data=data, includes={
            "tweets": includes_tweets,
            "users": [_make_user("100", "ercwl"), _make_user("200", "abdel")],
        })
        twitter_client._fetch_timeline_with_retry = MagicMock(return_value=iter([page]))
        return twitter_client.fetch_timeline(max_results=10)

    def _x_returns(self, twitter_client, *responses):
        twitter_client.client.posts.get_by_ids = MagicMock(side_effect=list(responses))
        return twitter_client.client.posts.get_by_ids

    def test_fetch_itself_looks_nothing_up(self, twitter_client):
        lookup = self._x_returns(twitter_client)
        [t] = self._timeline(twitter_client, [_rt_of_quote()[0]], [_rt_of_quote()[1]])
        assert t["quoted_tweet"] is None
        lookup.assert_not_called()

    def test_fill_fetches_only_the_post(self, twitter_client):
        tweet, original = _rt_of_quote()
        [t] = self._timeline(twitter_client, [tweet], [original])
        lookup = self._x_returns(twitter_client, SimpleNamespace(
            data=[_make_tweet(item_id=555, text="The draft standard", author_id="300",
                              referenced_tweets=[{"type": "replied_to", "id": "1"}])],
        ))
        twitter_client.client.users.get_by_ids.return_value = SimpleNamespace(
            data=[_make_user("300", "gabriel", "Gabriel")])

        twitter_client.fill_missing_quotes([t])

        assert lookup.call_args[1]["ids"] == ["555"]
        assert "expansions" not in lookup.call_args[1]  # its own parent is not billed
        assert t["quoted_tweet"] == {
            "author_username": "gabriel", "author_name": "Gabriel",
            "text": "The draft standard", "item_id": "555",
        }

    def test_known_previews_need_no_lookup(self, twitter_client):
        """The quote is expanded for another tweet, or is in the batch itself."""
        tweet, original = _rt_of_quote()
        other = _make_tweet(item_id=7, author_id="200", referenced_tweets=[{"type": "quoted", "id": "555"}])
        quoted = _make_tweet(item_id=555, text="Seen elsewhere", author_id="200")
        tweets = self._timeline(twitter_client, [tweet, other], [original, quoted])
        lookup = self._x_returns(twitter_client)
        twitter_client.fill_missing_quotes(tweets)
        lookup.assert_not_called()
        assert tweets[0]["quoted_tweet"]["text"] == "Seen elsewhere"

        tweet2, original2 = _rt_of_quote(rt_id=43, orig_id=998, quoted_id="556")
        batch = self._timeline(twitter_client, [tweet2], [original2])
        batch.append(dict(batch[0], item_id="556", text="In the batch", quoted_tweet=None,
                          raw_data={"referenced_tweets": None}))
        twitter_client.fill_missing_quotes(batch)
        lookup.assert_not_called()
        assert batch[0]["quoted_tweet"]["text"] == "In the batch"

    def test_unresolved_author_keeps_the_text(self, twitter_client):
        tweet, original = _rt_of_quote()
        [t] = self._timeline(twitter_client, [tweet], [original])
        self._x_returns(twitter_client, SimpleNamespace(
            data=[_make_tweet(item_id=555, text="Still shown", author_id="300")]))
        twitter_client.fill_missing_quotes([t])
        assert t["quoted_tweet"]["text"] == "Still shown"
        assert t["quoted_tweet"]["author_username"] == "unknown"

    def test_failed_chunk_keeps_the_others(self, twitter_client):
        tweets = []
        for n in range(2):
            tweet, original = _rt_of_quote(rt_id=40 + n, orig_id=900 + n, quoted_id=str(500 + n))
            tweets += self._timeline(twitter_client, [tweet], [original])
        twitter_client._with_retry = lambda call, what: call()
        self._x_returns(
            twitter_client,
            SimpleNamespace(data=[_make_tweet(item_id=500, text="first", author_id="200")]),
            requests.exceptions.HTTPError("X down"),
        )
        found = twitter_client._lookup_quote_previews(["500", "501"], chunk_size=1)
        assert list(found) == ["500"]

    def test_thread_fills_quotes_in_one_batch(self, twitter_client):
        twitter_client.fetch_tweet = MagicMock(side_effect=[
            {"item_id": "3", "raw_data": {"referenced_tweets": [{"type": "replied_to", "id": "2"}]}},
            {"item_id": "2", "raw_data": {"referenced_tweets": None}},
        ])
        twitter_client.fill_missing_quotes = MagicMock()
        tweets = twitter_client.fetch_thread("3")
        assert all(c.kwargs == {"fill_quotes": False} for c in twitter_client.fetch_tweet.call_args_list)
        twitter_client.fill_missing_quotes.assert_called_once_with(tweets)
