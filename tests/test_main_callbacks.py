"""Tests for the bot callbacks wired in main.init_components, built against mocks."""

import pytest
from unittest.mock import MagicMock, patch

import main


def _callbacks(redirect_base_url=None):
    """Run init_components with every component mocked; return (db, twitter, bot kwargs)."""
    names = [
        "TwitterClient", "ClaudeFilter", "DatabaseClient", "EmbeddingManager",
        "attach_db_error_handler", "BlogFetcher", "FeedFetcher", "MailboxFetcher",
        "NewsletterProcessor", "TelegramCurator", "DailyCurator",
    ]
    with patch.multiple(main, **{n: MagicMock() for n in names}):
        settings = MagicMock()
        settings.redirect_base_url = redirect_base_url
        settings.development_mode = True
        main.init_components(settings)
        db = main.DatabaseClient.return_value
        twitter = main.TwitterClient.return_value
        kwargs = main.TelegramCurator.call_args[1]
    return db, twitter, kwargs


@pytest.mark.asyncio
async def test_retweet_link_does_not_overwrite_stored_original():
    db, twitter, kwargs = _callbacks()
    stored = {"item_id": "999", "filter_score": 80, "filter_reason": "good", "domain": "eth"}
    db.get_item.side_effect = lambda i: stored if i == "999" else None
    twitter.fetch_tweet.return_value = {"item_id": "999", "is_retweet": True, "text": "orig"}

    result = await kwargs["like_tweet_callback"]("42")  # 42 = the retweet's id

    assert result is stored
    db.save_items.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_original_is_saved():
    db, twitter, kwargs = _callbacks()
    db.get_item.return_value = None
    fetched = {"item_id": "999", "is_retweet": True, "text": "orig"}
    twitter.fetch_tweet.return_value = fetched

    result = await kwargs["like_tweet_callback"]("42")

    assert result is fetched
    db.save_items.assert_called_once_with([fetched])


@pytest.mark.asyncio
async def test_stored_tweet_returned_without_fetch():
    db, twitter, kwargs = _callbacks()
    db.get_item.return_value = {"item_id": "42"}
    assert (await kwargs["like_tweet_callback"]("42"))["item_id"] == "42"
    twitter.fetch_tweet.assert_not_called()


@pytest.mark.asyncio
async def test_thread_fetch_saves_only_unknown_tweets():
    db, twitter, kwargs = _callbacks()
    t1, t2 = {"item_id": "1", "text": "a"}, {"item_id": "2", "text": "b"}
    twitter.fetch_thread.return_value = [t1, t2]
    db.get_items.return_value = {"1": {"item_id": "1", "filter_score": 80}}

    result = await kwargs["thread_callback"]("2")

    assert result == [t1, t2]
    db.save_items.assert_called_once_with([t2])


@pytest.mark.asyncio
async def test_thread_fetch_not_found():
    db, twitter, kwargs = _callbacks()
    twitter.fetch_thread.return_value = None
    assert await kwargs["thread_callback"]("2") is None
    db.save_items.assert_not_called()


@pytest.mark.asyncio
async def test_article_id_is_never_looked_up_on_x():
    db, twitter, kwargs = _callbacks()
    db.get_item.return_value = None
    assert await kwargs["like_tweet_callback"]("blog_1") is None
    twitter.fetch_tweet.assert_not_called()


@pytest.mark.asyncio
async def test_own_tracking_link_resolves_to_its_item():
    db, twitter, kwargs = _callbacks("https://bot.example")
    stored = {"item_id": "blog_1", "filter_score": 42}
    db.get_item.side_effect = lambda i: stored if i == "blog_1" else None
    assert await kwargs["capture_url_callback"]("https://bot.example/r/blog_1") is stored
    # An unknown one is refused, not captured as a page of its own
    assert await kwargs["capture_url_callback"]("https://bot.example/r/gone") is None
    db.get_item_by_url.assert_not_called()
    db.save_items.assert_not_called()


@pytest.mark.asyncio
async def test_captured_items_are_scored_against_the_real_threshold():
    """``filtered`` marks an item for --resend-unsent, so it must mean "passed"."""
    claude_filter = MagicMock()
    with patch.object(main, "ClaudeFilter", return_value=claude_filter), patch.multiple(
        main, **{n: MagicMock() for n in (
            "TwitterClient", "DatabaseClient", "EmbeddingManager", "attach_db_error_handler",
            "BlogFetcher", "FeedFetcher", "MailboxFetcher", "NewsletterProcessor",
            "TelegramCurator", "DailyCurator",
        )}
    ):
        settings = MagicMock(
            redirect_base_url=None, development_mode=True, filter_threshold=55, rag_enabled=False,
        )
        main.init_components(settings)
        score = main.NewsletterProcessor.call_args[1]["score"]
        score([{"item_id": "a"}])
    assert claude_filter.filter_tweets.call_args[1]["threshold"] == 55


def _newsletter_callbacks():
    """init_components with a threshold of 55; returns (db, processor, bot kwargs)."""
    names = [
        "TwitterClient", "ClaudeFilter", "DatabaseClient", "EmbeddingManager",
        "attach_db_error_handler", "BlogFetcher", "FeedFetcher", "MailboxFetcher",
        "NewsletterProcessor", "TelegramCurator", "DailyCurator",
    ]
    with patch.multiple(main, **{n: MagicMock() for n in names}):
        settings = MagicMock(redirect_base_url=None, development_mode=True, filter_threshold=55)
        main.init_components(settings)
        return (
            main.DatabaseClient.return_value, main.NewsletterProcessor.return_value,
            main.TelegramCurator.call_args[1],
        )


@pytest.mark.asyncio
async def test_newsletter_essay_reply_carries_its_id():
    db, newsletter, kwargs = _newsletter_callbacks()
    essay = {"item_id": "blog_e", "filter_score": 70}
    newsletter.from_page.return_value = {
        "title": "Charts", "kind": "essay", "entries": 8, "items": [essay], "fresh_ids": {"blog_e"},
    }
    reply = await kwargs["newsletter_callback"]("https://www.a16z.news/p/charts")
    assert reply["essay_id"] == "blog_e" and reply["items"] == [essay] and reply["entries"] == 8


@pytest.mark.asyncio
async def test_essay_links_skips_delivered_but_lists_every_rejected_link():
    db, newsletter, kwargs = _newsletter_callbacks()
    essay = {"item_id": "blog_e", "raw_data": {"newsletter_links": []}}
    db.get_item.return_value = essay
    new_good = {"item_id": "g1", "filter_score": 80}
    old_good = {"item_id": "g2", "filter_score": 80, "telegram_message_id": 9}
    new_low = {"item_id": "l1", "filter_score": 20}
    old_low = {"item_id": "l2", "filter_score": 20}
    newsletter.essay_links.return_value = {
        "title": "Charts", "kind": "digest", "entries": 4,
        "items": [new_good, old_good, new_low, old_low], "fresh_ids": {"g1", "l1"},
    }

    reply = await kwargs["essay_links_callback"]("blog_e")

    newsletter.essay_links.assert_called_once_with(essay)
    assert reply["items"] == [new_good] and reply["below"] == [new_low, old_low]
    assert reply["threshold"] == 55 and "essay_id" not in reply


@pytest.mark.asyncio
async def test_essay_links_of_a_missing_item():
    db, newsletter, kwargs = _newsletter_callbacks()
    db.get_item.return_value = None
    assert await kwargs["essay_links_callback"]("blog_e") is None
    newsletter.essay_links.assert_not_called()
