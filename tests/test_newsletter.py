"""Tests for the shared newsletter pipeline (web issue or email → scored items)."""

from unittest.mock import MagicMock

from src.blog_fetcher import BlogFetcher
from src.newsletter import MAX_REMEMBERED_ISSUES, NewsletterProcessor, clean_url, email_key


class TestCleanUrl:
    def test_strips_tracking_params_and_fragment(self):
        assert clean_url("https://a.b/p?utm_source=x&id=3&ref=nl#top") == "https://a.b/p?id=3"

    def test_leaves_plain_urls(self):
        assert clean_url("https://a.b/p") == "https://a.b/p"


def _extraction(entries, kind="digest", web_url=None):
    return {"kind": kind, "web_url": web_url, "entries": entries}


def _processor(entries, scored_ids=None, resolve=None, kind="digest", web_url=None):
    claude = MagicMock()
    claude.extract_newsletter.return_value = _extraction(entries, kind, web_url)
    bf = MagicMock()
    bf.build_post = BlogFetcher.build_post
    bf.resolve_url.side_effect = resolve or (lambda u: u)
    db = MagicMock()
    db.get_scored_ids.return_value = scored_ids or set()
    db.get_items.return_value = {}
    db.get_newsletter_issue.return_value = None

    def score(items):
        for it in items:
            it["filter_score"] = 80
        return items
    score = MagicMock(side_effect=score)
    return NewsletterProcessor(claude, bf, db, score=score), claude, bf, db, score


class TestProcess:
    def test_entries_become_scored_items_in_order(self):
        p, claude, bf, db, score = _processor([
            {"title": "A", "url": "https://x.io/a", "summary": "s", "author": None, "section": "Top"},
            {"title": "B", "url": "https://y.io/b?utm_campaign=nl", "summary": "", "author": "Bob", "section": None},
        ])
        result = p.process("Issue 9", "page text", issue_url="https://nl.io/9")

        assert result["entries"] == 2
        ids = [i["item_id"] for i in result["items"]]
        assert ids == [BlogFetcher.build_post(url="https://x.io/a", title="A")["item_id"],
                       BlogFetcher.build_post(url="https://y.io/b", title="B")["item_id"]]
        assert result["items"][1]["url"] == "https://y.io/b"
        assert result["items"][0]["raw_data"]["newsletter_url"] == "https://nl.io/9"
        assert result["items"][0]["raw_data"]["section"] == "Top"
        assert all(i["filter_score"] == 80 for i in result["items"])
        score.assert_called_once()

    def test_known_items_are_not_rescored(self):
        known_id = BlogFetcher.build_post(url="https://x.io/a", title="A")["item_id"]
        p, claude, bf, db, score = _processor(
            [{"title": "A", "url": "https://x.io/a", "summary": "", "author": None, "section": None},
             {"title": "B", "url": "https://x.io/b", "summary": "", "author": None, "section": None}],
            scored_ids={known_id},
        )
        db.get_items.return_value = {known_id: {"item_id": known_id, "filter_score": 30}}
        result = p.process("t", "text")
        assert [i["filter_score"] for i in result["items"]] == [30, 80]
        assert [i["item_id"] for i in score.call_args[0][0]] != [known_id]
        assert result["fresh_ids"] == {result["items"][1]["item_id"]}  # only what this call scored

    def test_empty_text_or_no_entries(self):
        p, claude, *_ = _processor([])
        assert p.process("t", "   ") == {
            "title": "t", "kind": "digest", "entries": 0, "items": [], "fresh_ids": set(),
        }
        claude.extract_newsletter.assert_not_called()
        assert p.process("t", "some text")["entries"] == 0

    def test_from_email_resolves_tracking_links(self):
        p, claude, bf, db, score = _processor(
            [{"title": "A", "url": "https://substack.com/redirect/abc?j=1", "summary": "", "author": None, "section": None}],
            resolve=lambda u: "https://real.io/post?utm_source=substack",
        )
        result = p.from_email({"subject": "Ethereal #3", "sender": "hi@ethereal.io", "text": "body"})
        item = result["items"][0]
        assert item["url"] == "https://real.io/post"
        assert item["raw_data"]["newsletter_from"] == "hi@ethereal.io"
        assert item["raw_data"]["newsletter_url"] == "mailto:hi@ethereal.io"

    def test_from_email_keeps_link_when_resolution_fails(self):
        p, *_ = _processor(
            [{"title": "A", "url": "https://real.io/a", "summary": "", "author": None, "section": None}],
            resolve=lambda u: None,
        )
        assert p.from_email({"subject": "s", "sender": "", "text": "b"})["items"][0]["url"] == "https://real.io/a"

    def test_from_page(self):
        p, claude, bf, *_ = _processor(
            [{"title": "A", "url": "https://real.io/a", "summary": "", "author": None, "section": None}]
        )
        bf.fetch_page.return_value = {"url": "https://nl.io/1", "title": "NL 1", "text": "body"}
        result = p.from_page("https://nl.io/1")
        assert result["title"] == "NL 1" and result["entries"] == 1
        claude.extract_newsletter.assert_called_once_with("NL 1", "body")

    def test_from_page_unreachable(self):
        p, claude, bf, *_ = _processor([])
        bf.fetch_page.return_value = None
        assert p.from_page("https://nl.io/1")["entries"] == 0


ENTRY = {"title": "A", "url": "https://t.co/r/1", "summary": "", "author": None, "section": None}


class TestEmailRetries:
    def test_retry_reuses_extraction_and_resolution(self):
        resolved = iter([None, "https://real.io/a"])  # redirect fails, then works
        p, claude, bf, db, score = _processor([ENTRY], resolve=lambda u: next(resolved))
        mail = {"uid": "7", "message_id": "<m@x>", "subject": "s", "sender": "a@b", "text": "body"}
        first = p.from_email(mail)
        claude.extract_newsletter.return_value = _extraction([])  # LLM would miss it now
        second = p.from_email(mail)
        assert claude.extract_newsletter.call_count == 1
        assert bf.resolve_url.call_count == 1
        assert [i["item_id"] for i in second["items"]] == [i["item_id"] for i in first["items"]]

    def test_forget_and_other_emails_extract_again(self):
        p, claude, *_ = _processor([ENTRY])
        mail = {"uid": "7", "subject": "s", "sender": "a@b", "text": "body"}
        p.from_email(mail)
        p.from_email({**mail, "uid": "8"})
        assert claude.extract_newsletter.call_count == 2
        p.forget_email(mail)
        p.from_email(mail)
        assert claude.extract_newsletter.call_count == 3

    def test_web_issues_are_not_remembered(self):
        p, claude, *_ = _processor([ENTRY])
        p.process("t", "text")
        p.process("t", "text")
        assert claude.extract_newsletter.call_count == 2

    def test_memory_is_bounded(self):
        p, *_ = _processor([ENTRY])
        for n in range(MAX_REMEMBERED_ISSUES + 5):
            p.from_email({"uid": str(n), "subject": "s", "sender": "", "text": "b"})
        assert len(p._issue_entries) == MAX_REMEMBERED_ISSUES
        assert email_key({"uid": "0"}) not in p._issue_entries

    def test_known_rows_read_before_fresh_scores_are_saved(self):
        known_id = BlogFetcher.build_post(url="https://x.io/a", title="A")["item_id"]
        p, claude, bf, db, score = _processor(
            [{**ENTRY, "url": "https://x.io/a"}, {**ENTRY, "title": "B", "url": "https://x.io/b"}],
            scored_ids={known_id},
        )
        db.get_items.side_effect = RuntimeError("db read failed")
        try:
            p.process("t", "text")
        except RuntimeError:
            pass
        score.assert_not_called()  # nothing persisted, so the retry still sees B as fresh


ESSAY_MAIL = {
    "uid": "9", "message_id": "<e@x>", "subject": "Charts of the Break",
    "sender": "a16z@substack.com", "sender_name": "a16z", "text":
    "Paid consumer AI is growing <https://t.co/r/chart>.\nAs we wrote before <https://t.co/r/old>, agents shop.",
}


class TestEssays:
    def _essay(self, web_url="https://t.co/r/web", entries=None, scored_ids=None):
        resolved = {"https://t.co/r/web": "https://www.a16z.news/p/charts?utm_source=email"}
        return _processor(
            entries if entries is not None else [ENTRY, {**ENTRY, "title": "B", "url": "https://t.co/r/2"}],
            kind="essay", web_url=web_url, scored_ids=scored_ids,
            resolve=lambda u: resolved.get(u, u.replace("t.co/r", "real.io")),
        )

    def test_essay_is_scored_as_one_article(self):
        p, claude, bf, db, score = self._essay()
        result = p.from_email(ESSAY_MAIL)

        assert result["kind"] == "essay" and result["entries"] == 2
        [essay] = result["items"]
        assert essay["url"] == "https://www.a16z.news/p/charts"  # resolved, tracking dropped
        assert essay["title"] == "Charts of the Break"
        assert essay["author_name"] == "a16z"
        assert "<https://" not in essay["article"]["body"]
        assert "Paid consumer AI is growing." in essay["article"]["body"]
        assert essay["raw_data"]["newsletter_kind"] == "essay"
        assert [e["url"] for e in essay["raw_data"]["newsletter_links"]] == [
            "https://t.co/r/1", "https://t.co/r/2",  # kept unresolved until asked for
        ]
        assert bf.resolve_url.call_count == 1  # only the web address
        assert result["fresh_ids"] == {essay["item_id"]}
        score.assert_called_once()

    def test_essay_retry_reuses_extraction(self):
        p, claude, *_ = self._essay()
        first = p.from_email(ESSAY_MAIL)
        claude.extract_newsletter.return_value = _extraction([ENTRY])  # LLM says digest now
        second = p.from_email(ESSAY_MAIL)
        assert claude.extract_newsletter.call_count == 1
        assert second["kind"] == "essay"
        assert second["items"][0]["item_id"] == first["items"][0]["item_id"]

    def test_essay_without_web_address_falls_back_to_links(self):
        p, *_ = self._essay(web_url=None)
        result = p.from_email(ESSAY_MAIL)
        assert result["kind"] == "digest"
        assert [i["url"] for i in result["items"]] == ["https://real.io/1", "https://real.io/2"]

    def test_web_issue_essay_uses_the_page_url(self):
        p, *_ = self._essay(web_url=None)
        result = p.process("Charts", "text", issue_url="https://www.a16z.news/p/charts")
        assert result["kind"] == "essay"
        assert result["items"][0]["url"] == "https://www.a16z.news/p/charts"

    def test_essay_without_links_is_still_scored(self):
        p, *_ = self._essay(entries=[])
        result = p.from_email(ESSAY_MAIL)
        assert result["kind"] == "essay" and result["entries"] == 0
        assert len(result["items"]) == 1

    def test_essay_links_scores_the_kept_links(self):
        p, claude, bf, db, score = self._essay()
        [essay] = p.from_email(ESSAY_MAIL)["items"]
        score.reset_mock()

        result = p.essay_links(essay)

        assert result["kind"] == "digest" and result["entries"] == 2
        assert [i["url"] for i in result["items"]] == ["https://real.io/1", "https://real.io/2"]
        item = result["items"][0]
        assert item["raw_data"]["newsletter_title"] == "Charts of the Break"
        assert item["raw_data"]["newsletter_sender_name"] == "a16z"
        assert "newsletter_links" not in item["raw_data"]
        assert claude.extract_newsletter.call_count == 1  # no new extraction
        score.assert_called_once()

    def test_essay_links_skips_the_essay_itself(self):
        p, *_ = self._essay(entries=[{**ENTRY, "url": "https://www.a16z.news/p/charts"}, ENTRY])
        [essay] = p.from_email(ESSAY_MAIL)["items"]
        result = p.essay_links(essay)
        assert [i["url"] for i in result["items"]] == ["https://real.io/1"]


class TestEssayMemoryAndKnownRows:
    ESSAY_URL = "https://www.a16z.news/p/charts"

    def _essay(self, **kw):
        return TestEssays()._essay(**kw)

    def test_extraction_saved_before_scoring(self):
        p, claude, bf, db, score = self._essay()
        score.side_effect = lambda items: (_ for _ in ()).throw(AssertionError("scored first"))
        db.save_newsletter_issue.side_effect = RuntimeError("db down")
        try:
            p.from_email(ESSAY_MAIL)
        except RuntimeError:
            pass
        saved = db.save_newsletter_issue.call_args.args[0]
        assert saved["email_key"] == "<e@x>" and saved["kind"] == "essay"
        assert saved["essay_url"] == self.ESSAY_URL
        assert [e["url"] for e in saved["entries"]] == ["https://t.co/r/1", "https://t.co/r/2"]

    def test_restart_reuses_a_saved_essay(self):
        p, claude, bf, db, score = self._essay()
        db.get_newsletter_issue.return_value = {
            "email_key": "<e@x>", "kind": "essay", "essay_url": self.ESSAY_URL,
            "entries": [ENTRY], "header_sent": True, "essay_listed": False,
        }
        result = p.from_email(ESSAY_MAIL)
        claude.extract_newsletter.assert_not_called()
        db.save_newsletter_issue.assert_not_called()
        assert result["kind"] == "essay" and result["entries"] == 1
        assert result["items"][0]["url"] == self.ESSAY_URL
        assert result["header_sent"] is True and result["essay_listed"] is False

    def test_restart_reuses_saved_digest_links(self):
        p, claude, bf, db, score = self._essay()
        db.get_newsletter_issue.return_value = {
            "email_key": "<e@x>", "kind": "digest", "essay_url": None,
            "entries": [{**ENTRY, "url": "https://real.io/a"}, {**ENTRY, "url": "https://real.io/b"}],
        }
        result = p.from_email(ESSAY_MAIL)  # the LLM would now say essay
        claude.extract_newsletter.assert_not_called()
        bf.resolve_url.assert_not_called()  # saved links are already resolved
        assert result["kind"] == "digest"
        assert [i["url"] for i in result["items"]] == ["https://real.io/a", "https://real.io/b"]

    def test_mark_and_forget(self):
        p, claude, bf, db, score = self._essay()
        p.from_email(ESSAY_MAIL)
        p.mark_issue(ESSAY_MAIL, header_sent=True)
        db.update_newsletter_issue.assert_called_once_with(
            "<e@x>", {"header_sent": True, "essay_listed": False, "listed_ids": []},
        )
        assert p.from_email(ESSAY_MAIL)["header_sent"] is True  # memory updated too
        db.update_newsletter_issue.side_effect = RuntimeError("down")
        p.mark_issue(ESSAY_MAIL, essay_listed=True)  # logged, not raised
        # The write after a failed one carries every flag, repairing it
        db.update_newsletter_issue.side_effect = None
        p.mark_issue(ESSAY_MAIL, essay_listed=True)
        assert db.update_newsletter_issue.call_args.args[1] == {
            "header_sent": True, "essay_listed": True, "listed_ids": [],
        }
        p.forget_email(ESSAY_MAIL)
        db.delete_newsletter_issue.assert_called_once_with("<e@x>")
        db.delete_newsletter_issue.side_effect = RuntimeError("down")
        p.forget_email(ESSAY_MAIL)  # logged, not raised

    def test_web_issues_are_not_saved(self):
        p, claude, bf, db, score = self._essay(web_url=None)
        p.process("Charts", "text", issue_url=self.ESSAY_URL)
        db.get_newsletter_issue.assert_not_called()
        db.save_newsletter_issue.assert_not_called()

    def test_known_essay_offers_its_stored_links(self):
        essay_id = BlogFetcher.build_post(url=self.ESSAY_URL, title="x")["item_id"]
        p, claude, bf, db, score = self._essay(scored_ids={essay_id})
        db.get_items.return_value = {essay_id: {
            "item_id": essay_id, "filter_score": 70,
            "raw_data": {"newsletter_kind": "essay", "newsletter_links": []},
        }}
        assert p.from_email(ESSAY_MAIL)["entries"] == 0  # not this extraction's 2

    def test_known_stub_is_rescored_as_the_essay(self):
        essay_id = BlogFetcher.build_post(url=self.ESSAY_URL, title="x")["item_id"]
        p, claude, bf, db, score = self._essay(scored_ids={essay_id})
        db.get_items.return_value = {essay_id: {
            "item_id": essay_id, "url": self.ESSAY_URL, "filter_score": 8,
            "raw_data": {"section": None}, "telegram_message_id": 41, "sent_to_telegram": None,
        }}
        result = p.from_email(ESSAY_MAIL)
        [essay] = result["items"]
        score.assert_called_once()
        assert essay["filter_score"] == 80  # the essay's text was scored
        assert essay["raw_data"]["newsletter_links"]  # and its links kept
        assert essay["telegram_message_id"] == 41  # still known as delivered
        assert result["fresh_ids"] == {essay_id}

    def test_known_essay_is_not_rescored(self):
        essay_id = BlogFetcher.build_post(url=self.ESSAY_URL, title="x")["item_id"]
        p, claude, bf, db, score = self._essay(scored_ids={essay_id})
        row = {"item_id": essay_id, "filter_score": 70, "raw_data": {"newsletter_kind": "essay"}}
        db.get_items.return_value = {essay_id: row}
        result = p.from_email(ESSAY_MAIL)
        score.assert_not_called()
        assert result["items"] == [row] and result["fresh_ids"] == set()

    def test_unscored_row_keeps_its_delivery(self):
        p, claude, bf, db, score = _processor([{**ENTRY, "url": "https://x.io/a"}])
        item_id = BlogFetcher.build_post(url="https://x.io/a", title="A")["item_id"]
        db.get_items.return_value = {item_id: {
            "item_id": item_id, "filter_score": None, "telegram_message_id": 12,
            "sent_to_telegram": None,
        }}
        [item] = p.process("t", "text")["items"]
        assert item["telegram_message_id"] == 12 and item["filter_score"] == 80


class TestEmailKey:
    def test_message_id_wins(self):
        assert email_key({"message_id": "<m@x>", "uid": "7"}) == "<m@x>"

    def test_uid_is_scoped_to_folder_and_uidvalidity(self):
        a = {"uid": "7", "mailbox": "imap.x/Bot", "uidvalidity": "100"}
        assert email_key(a) == "uid:imap.x/Bot:100:7"
        assert email_key({**a, "uidvalidity": "101"}) != email_key(a)
        assert email_key({**a, "mailbox": "imap.x/Other"}) != email_key(a)

    def test_cache_evicts_least_recently_used(self):
        p, claude, bf, db, score = _processor([ENTRY])
        first = {"uid": "0", "subject": "s", "sender": "", "text": "b"}
        p.from_email(first)
        for n in range(1, MAX_REMEMBERED_ISSUES):
            p.from_email({**first, "uid": str(n)})
        p.from_email(first)  # used again: now the most recent
        p.from_email({**first, "uid": "new"})
        assert email_key(first) in p._issue_entries
        assert email_key({**first, "uid": "1"}) not in p._issue_entries


DIGEST_MAIL = {"uid": "3", "message_id": "<d@x>", "subject": "Digest", "sender": "a@b", "text": "body"}


class TestDigestOwnership:
    def test_scored_links_are_claimed_before_scoring(self):
        p, claude, bf, db, score = _processor([ENTRY, {**ENTRY, "url": "https://t.co/r/2"}])
        order = []
        db.update_newsletter_issue.side_effect = lambda key, f: order.append(("claim", key, f))
        score.side_effect = lambda items: order.append(("score",)) or items

        result = p.from_email(DIGEST_MAIL)

        ids = sorted(i["item_id"] for i in result["items"])
        assert order == [("claim", "<d@x>", {"scored_ids": ids}), ("score",)]
        assert result["own_ids"] == set(ids) and result["listed_ids"] == set()

    def test_failed_claim_scores_nothing(self):
        p, claude, bf, db, score = _processor([ENTRY])
        db.update_newsletter_issue.side_effect = RuntimeError("db down")
        try:
            p.from_email(DIGEST_MAIL)
        except RuntimeError:
            pass
        score.assert_not_called()

    def test_restart_remembers_what_this_email_scored_and_listed(self):
        known = BlogFetcher.build_post(url="https://real.io/a", title="A")["item_id"]
        p, claude, bf, db, score = _processor([], scored_ids={known})
        db.get_newsletter_issue.return_value = {
            "email_key": "<d@x>", "kind": "digest", "essay_url": None,
            "entries": [{**ENTRY, "url": "https://real.io/a"}],
            "scored_ids": [known], "listed_ids": ["blog_other"],
        }
        result = p.from_email(DIGEST_MAIL)
        score.assert_not_called()
        assert result["fresh_ids"] == set()
        assert result["own_ids"] == {known} and result["listed_ids"] == {"blog_other"}

    def test_web_issues_claim_nothing(self):
        p, claude, bf, db, score = _processor([ENTRY])
        result = p.process("t", "text")
        db.update_newsletter_issue.assert_not_called()
        assert result["own_ids"] == result["fresh_ids"]

    def test_mark_issue_writes_listed_ids(self):
        p, claude, bf, db, score = _processor([ENTRY])
        p.from_email(DIGEST_MAIL)
        db.update_newsletter_issue.reset_mock()
        p.mark_issue(DIGEST_MAIL, listed_ids=["blog_a"])
        assert db.update_newsletter_issue.call_args.args[1]["listed_ids"] == ["blog_a"]
