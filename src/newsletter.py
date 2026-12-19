"""Newsletter issue → scored items.

One place for the pipeline shared by ``/newsletter <url>`` and the mailbox
step of the daily run: issue text → LLM extraction of the linked items →
items (deduplicated against the store) → scoring.

The same extraction call labels the issue a digest (a list of links: each
link is scored) or an essay (one piece of writing whose links are
references: the issue itself is scored as one article, and its links are
kept on that item for ``essay_links``, the "score its links instead" button).
"""

import logging
import re
from collections import OrderedDict
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from src.blog_fetcher import BlogFetcher

logger = logging.getLogger(__name__)

# Emails whose extracted links are remembered until acknowledged
MAX_REMEMBERED_ISSUES = 50

# Inline links of the page text (``anchor <url>``): dropped from an essay's body
INLINE_LINK = re.compile(r"[ \t]*<https?://[^>\s]*>")

# Delivery state of a stored row, carried onto a rebuilt item so the caller
# can tell it was already sent
DELIVERY_FIELDS = ("sent_to_telegram", "telegram_message_id", "telegram_chat_id")

# Delivery progress kept per email (newsletter_issues columns)
PROGRESS_FIELDS = ("header_sent", "essay_listed", "listed_ids")

TRACKING_PARAMS = ("utm_", "ref", "ref_src", "mc_cid", "mc_eid", "fbclid", "gclid", "_hsenc", "_hsmi")


def clean_url(url: str) -> str:
    """Drop fragment and common tracking query params so the same article
    gets the same item id whichever newsletter linked it."""
    parsed = urlparse(url)
    query = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not any(k == p or k.startswith(p) for p in TRACKING_PARAMS)
    ]
    return urlunparse(parsed._replace(query=urlencode(query), fragment=""))


def email_key(mail: dict) -> str:
    """Stable identity of an email across runs: its Message-ID, else its UID
    scoped to the folder and its UIDVALIDITY (a UID alone is reused when the
    folder is recreated, or names another email in another folder)."""
    if mail.get("message_id"):
        return mail["message_id"]
    return f"uid:{mail.get('mailbox') or '?'}:{mail.get('uidvalidity') or '?'}:{mail.get('uid')}"


class NewsletterProcessor:
    """Extract, dedupe and score the links in a newsletter issue."""

    def __init__(
        self,
        claude,
        blog_fetcher: BlogFetcher,
        db,
        score: Callable[[list[dict]], list[dict]],
    ):
        """
        Args:
            claude: ClaudeFilter (for ``extract_newsletter``)
            blog_fetcher: BlogFetcher (page fetch, item building, link resolution)
            db: DatabaseClient
            score: function(items) → items, scoring and persisting new items
        """
        self.claude = claude
        self.blog_fetcher = blog_fetcher
        self.db = db
        self.score = score
        # issue key → extraction (kind, entries, essay URL; links resolved). A retried email reuses
        # them, so every attempt covers the same links with the same ids
        # however the LLM or a redirect behaves the second time. In memory:
        # a restart re-extracts.
        self._issue_entries: OrderedDict[str, dict] = OrderedDict()

    # ------------------------------------------------------------ entry points

    def from_page(self, url: str) -> dict:
        """An issue published on the web (``/newsletter <url>``)."""
        page = self.blog_fetcher.fetch_page(url)
        if not page:
            return {"title": url, "entries": 0, "items": []}
        return self.process(page["title"], page["text"], issue_url=url)

    def from_email(self, mail: dict) -> dict:
        """An issue received by email (``parse_email`` output). Its links are
        remembered until ``forget_email`` (called once it is acknowledged)."""
        sender = mail.get("sender") or ""
        issue_url = f"mailto:{sender}" if sender else None
        return self.process(
            mail.get("subject") or "(no subject)",
            mail.get("text") or "",
            issue_url=issue_url,
            extra_raw={"newsletter_from": sender, "newsletter_sender_name": mail.get("sender_name")},
            resolve_links=True,
            issue_key=email_key(mail),
        )

    def forget_email(self, mail: dict) -> None:
        """Drop what was kept for an acknowledged email (memory and store)."""
        key = email_key(mail)
        self._issue_entries.pop(key, None)
        try:
            self.db.delete_newsletter_issue(key)
        except Exception as e:
            logger.warning(f"Could not delete the saved extraction of {key}: {e}")

    def mark_issue(self, mail: dict, **fields) -> None:
        """Record delivery progress of an email's issue (``header_sent``,
        ``essay_listed``, ``listed_ids``), so a retry, even after a restart,
        skips what went out. A failed write is logged: the retry then repeats
        that message."""
        key = email_key(mail)
        issue = self._issue_entries.get(key)
        if issue is not None:
            issue.update(fields)
            # Write all progress known so far: a later write repairs a failed one
            fields = {k: issue[k] for k in PROGRESS_FIELDS if k in issue}
        try:
            self.db.update_newsletter_issue(key, fields)
        except Exception as e:
            logger.warning(f"Could not record {fields} for {key}: {e}")

    # ----------------------------------------------------------------- pipeline

    def process(
        self,
        title: str,
        text: str,
        issue_url: Optional[str] = None,
        extra_raw: Optional[dict] = None,
        resolve_links: bool = False,
        issue_key: Optional[str] = None,
    ) -> dict:
        """Returns {title, kind, entries, items, fresh_ids, header_sent,
        essay_listed} where ``items`` are the issue's items in order, each
        scored (fresh ones now, known ones from the store), and ``fresh_ids``
        the ids this call sent to scoring. A digest's items are its links; an
        essay's single item is the issue itself. ``entries`` is how many
        links the issue has either way.

        With ``issue_key`` (an email) the extraction is saved per email
        before anything is scored, and every later attempt, after a restart
        too, reuses it: same kind, same links, same ids."""
        empty = {"title": title, "kind": "digest", "entries": 0, "items": [], "fresh_ids": set()}
        if not text.strip():
            return empty
        extraction = self._load_issue(issue_key) if issue_key else None
        if extraction is None:
            extraction = self._extract(title, text, issue_url, resolve_links)
            if extraction is None:
                return empty
            if issue_key:
                extraction = {
                    **extraction, "header_sent": False, "essay_listed": False,
                    "scored_ids": [], "listed_ids": [],
                }
                self.db.save_newsletter_issue({
                    "email_key": issue_key, "title": title, "kind": extraction["kind"],
                    "essay_url": extraction["essay_url"], "entries": extraction["entries"],
                })
                self._remember(issue_key, extraction)
        progress = {
            "header_sent": bool(extraction.get("header_sent")),
            "essay_listed": bool(extraction.get("essay_listed")),
        }

        entries = extraction["entries"]
        if extraction["essay_url"]:
            sender = (extra_raw or {}).get("newsletter_sender_name")
            post = self.blog_fetcher.build_post(
                url=extraction["essay_url"], title=title,
                body=INLINE_LINK.sub("", text), author=sender, source="newsletter",
                original_url=issue_url,
                extra_raw={
                    "newsletter_url": issue_url, "newsletter_title": title,
                    "newsletter_kind": "essay",
                    # Kept for "score its links instead"; resolved only then
                    "newsletter_links": entries, "newsletter_resolve": resolve_links,
                    **(extra_raw or {}),
                },
            )
            # A stored row that is not this essay's (a newsletter stub, a
            # feed entry) is scored again with the essay's text and links
            result = self._score_posts(title, [post], rescore_unless_essay=True)
            links = len(entries)
            if result["items"] and post["item_id"] not in result["fresh_ids"]:
                # Stored as an essay before (another email of the same post):
                # the button offers that row's links
                links = len(((result["items"][0].get("raw_data") or {}).get("newsletter_links")) or [])
            logger.info(f"Newsletter '{title}': essay with {links} links")
            return {**result, "kind": "essay", "entries": links, **progress}

        def _claim(fresh_ids: set[str]) -> None:
            # Saved before the scores: once they are, a retry sees these links
            # as known and would otherwise not know this email scored them
            owned = sorted(set(extraction.get("scored_ids") or []) | fresh_ids)
            self.db.update_newsletter_issue(issue_key, {"scored_ids": owned})
            extraction["scored_ids"] = owned

        posts = self._entry_posts(title, entries, issue_url, extra_raw)
        result = self._score_posts(title, posts, before_scoring=_claim if issue_key else None)
        logger.info(f"Newsletter '{title}': {len(entries)} links, {len(result['fresh_ids'])} new")
        return {
            **result, "kind": "digest", "entries": len(entries), **progress,
            # Links this email scored, on this attempt or an earlier one, and
            # those its below-threshold list already showed
            "own_ids": set(extraction.get("scored_ids") or []) | result["fresh_ids"],
            "listed_ids": set(extraction.get("listed_ids") or []),
        }

    def essay_links(self, essay: dict) -> dict:
        """Score the links of an issue that was scored as an essay (the
        stored essay item), as if it had been a digest. Same shape as
        ``process``."""
        raw = essay.get("raw_data") or {}
        title = raw.get("newsletter_title") or essay.get("title") or ""
        entries = list(raw.get("newsletter_links") or [])
        if raw.get("newsletter_resolve"):
            entries = self._resolve(entries)
        issue_url = raw.get("newsletter_url")
        extra_raw = {
            k: raw[k] for k in ("newsletter_from", "newsletter_sender_name") if k in raw
        }
        posts = [
            p for p in self._entry_posts(title, entries, issue_url, extra_raw)
            if p["item_id"] != essay.get("item_id")
        ]
        result = self._score_posts(title, posts)
        logger.info(f"Essay '{title}': {len(posts)} links, {len(result['fresh_ids'])} new")
        return {**result, "kind": "digest", "entries": len(posts)}

    def _load_issue(self, key: str) -> Optional[dict]:
        """An email's saved extraction: memory first, then the store."""
        issue = self._issue_entries.get(key)
        if issue is not None:
            self._issue_entries.move_to_end(key)  # least recently used goes first
            return issue
        row = self.db.get_newsletter_issue(key)
        if not row:
            return None
        issue = {
            "kind": row.get("kind") or "digest", "essay_url": row.get("essay_url"),
            "entries": list(row.get("entries") or []),
            "header_sent": bool(row.get("header_sent")),
            "essay_listed": bool(row.get("essay_listed")),
            "scored_ids": list(row.get("scored_ids") or []),
            "listed_ids": list(row.get("listed_ids") or []),
        }
        logger.info(f"Reusing the saved extraction of {key} ({issue['kind']})")
        self._remember(key, issue)
        return issue

    def _remember(self, key: str, issue: dict) -> None:
        self._issue_entries[key] = issue
        while len(self._issue_entries) > MAX_REMEMBERED_ISSUES:
            self._issue_entries.popitem(last=False)

    def _extract(
        self, title: str, text: str, issue_url: Optional[str], resolve_links: bool,
    ) -> Optional[dict]:
        """Extraction with links resolved: {kind, entries, essay_url}, where
        ``essay_url`` is set when the issue is scored as an essay (its links
        are kept unresolved). None when there is nothing to score."""
        extraction = self.claude.extract_newsletter(title, text)
        entries = extraction.get("entries") or []
        essay_url = None
        if extraction.get("kind") == "essay":
            web_url = extraction.get("web_url")
            if web_url and resolve_links:
                final = self.blog_fetcher.resolve_url(web_url)
                if final and final.startswith(("http://", "https://")):
                    web_url = final
            if not web_url and issue_url and issue_url.startswith(("http://", "https://")):
                web_url = issue_url
            if web_url:
                essay_url = clean_url(web_url)
            else:
                logger.info(f"Essay '{title}' has no web address; scoring its links instead")
        if essay_url is None:
            if not entries:
                return None
            if resolve_links:
                entries = self._resolve(entries)
        return {
            "kind": "essay" if essay_url else "digest", "entries": entries,
            "essay_url": essay_url,
        }

    def _entry_posts(
        self, title: str, entries: list[dict], issue_url: Optional[str],
        extra_raw: Optional[dict],
    ) -> list[dict]:
        """One item per distinct link."""
        posts = []
        seen: set[str] = set()
        for e in entries:
            post = self.blog_fetcher.build_post(
                url=clean_url(e["url"]), title=e["title"], body=e.get("summary") or "",
                author=e.get("author"), source="newsletter",
                original_url=issue_url,
                extra_raw={
                    "newsletter_url": issue_url, "newsletter_title": title,
                    "section": e.get("section"), **(extra_raw or {}),
                },
            )
            if post["item_id"] in seen:
                continue
            seen.add(post["item_id"])
            posts.append(post)
        return posts

    def _score_posts(
        self, title: str, items: list[dict], rescore_unless_essay: bool = False,
        before_scoring: Optional[Callable[[set[str]], None]] = None,
    ) -> dict:
        """Score the items not scored before; known ones come from the store.
        A fresh item takes the delivery state of its stored row, if any (an
        unscored item can still have been sent by hand).
        ``rescore_unless_essay``: also score known rows not saved as an essay.
        ``before_scoring(fresh ids)`` runs first; if it raises, nothing is scored.
        Returns {title, items (in order), fresh_ids}."""
        ids = [i["item_id"] for i in items]
        already = self.db.get_scored_ids(ids) if items else set()
        # Read the stored rows before scoring: once fresh scores are saved, a
        # failure here would make the retry treat them as known (never listed)
        stored = self.db.get_items(ids) if items else {}

        def _is_fresh(item: dict) -> bool:
            if item["item_id"] not in already:
                return True
            row = stored.get(item["item_id"]) or {}
            return rescore_unless_essay and (row.get("raw_data") or {}).get("newsletter_kind") != "essay"

        fresh = [i for i in items if _is_fresh(i)]
        for item in fresh:
            row = stored.get(item["item_id"]) or {}
            item.update({k: row[k] for k in DELIVERY_FIELDS if row.get(k)})
        if fresh:
            if before_scoring:
                before_scoring({i["item_id"] for i in fresh})
            self.score(fresh)
        scored = {i["item_id"]: i for i in fresh}
        ordered = [scored.get(i["item_id"]) or stored.get(i["item_id"]) for i in items]
        return {
            "title": title, "items": [i for i in ordered if i],
            "fresh_ids": {i["item_id"] for i in fresh},
        }

    def _resolve(self, entries: list[dict]) -> list[dict]:
        """Follow every link to its destination: email links are almost all
        click-tracking redirects, and the item id is derived from the URL."""
        out = []
        for e in entries:
            final = self.blog_fetcher.resolve_url(e["url"])
            if final and final.startswith(("http://", "https://")):
                e = {**e, "url": clean_url(final)}
            out.append(e)
        return out
