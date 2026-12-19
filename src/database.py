"""Supabase database client: items, signals, embeddings, profiles."""

import base64
import binascii
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from supabase import create_client, Client

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_public_key(key: str) -> bool:
    """True for Supabase's public client keys (publishable or legacy anon JWT).

    The schema grants nothing to those (see
    scripts/migrations/2026-12-05_server_key_only.sql), so using one only
    yields permission errors later; better to stop at startup.
    """
    if key.startswith("sb_publishable_"):
        return True
    parts = key.split(".")
    if len(parts) != 3:
        return False
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return False
    return isinstance(claims, dict) and claims.get("role") == "anon"


class DatabaseClient:
    """Supabase database client for the preference store."""

    def __init__(self, url: str, key: str):
        """Initialize Supabase client.

        Args:
            url: Supabase project URL
            key: Supabase secret key (sb_secret_... or legacy service_role JWT)

        Raises:
            ValueError: ``key`` is a public anon/publishable key.
        """
        if is_public_key(key):
            raise ValueError(
                "SUPABASE_KEY is the public anon/publishable key. Use the "
                "project's secret key (Project Settings → API Keys → secret, "
                "or the legacy service_role key)."
            )
        self.client: Client = create_client(url, key)
        # supabase-py builds its PostgREST client lazily on first use; build
        # it now, before worker threads (asyncio.to_thread) share the client.
        _ = self.client.postgrest
        logger.info("Database client initialized")

    # ================================================================ items

    @staticmethod
    def _item_record(item: dict) -> dict:
        """Map an in-memory item dict onto the items table."""
        content_type = item.get("content_type", "tweet")
        source = item.get("source")
        if not source:
            if content_type == "tweet":
                source = "twitter"
            else:
                source = (item.get("raw_data") or {}).get("source") or "blog"
        title = item.get("title")
        if not title and item.get("article"):
            title = item["article"].get("title")
        return {
            "item_id": item["item_id"],
            "source": source,
            "content_type": content_type,
            "url": item.get("url"),
            "title": title,
            "author_username": item.get("author_username"),
            "author_name": item.get("author_name"),
            "text": item.get("text") or "",
            "created_at": item.get("created_at"),
            "metrics": item.get("metrics"),
            "raw_data": item.get("raw_data"),
            "is_retweet": bool(item.get("is_retweet", False)),
            "domain": item.get("domain"),
            "filtered": bool(item.get("filtered", False)),
            "filter_score": item.get("filter_score"),
            "filter_reason": item.get("filter_reason"),
            "exploration": bool(item.get("exploration", False)),
        }

    def save_items(self, items: list[dict]) -> list[dict]:
        """Bulk upsert items (tweets, blog posts, notes, imports).

        Returns:
            List of saved records
        """
        if not items:
            logger.warning("No items to save")
            return []

        records = [self._item_record(i) for i in items]
        try:
            result = (
                self.client.table("items")
                .upsert(records, on_conflict="item_id")
                .execute()
            )
            logger.info(f"Saved {len(result.data)} items to database")
            return result.data
        except Exception as e:
            logger.error(f"Error saving items: {e}")
            raise

    def get_item(self, item_id: str) -> Optional[dict]:
        """Get an item by id."""
        try:
            result = (
                self.client.table("items")
                .select("*")
                .eq("item_id", item_id)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"Error getting item: {e}")
            raise

    def get_item_by_url(self, url: str) -> Optional[dict]:
        """Get an item by exact URL."""
        try:
            result = (
                self.client.table("items")
                .select("*")
                .eq("url", url)
                .limit(1)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"Error getting item by url: {e}")
            return None

    def get_items(self, item_ids: list[str], chunk_size: int = 200) -> dict[str, dict]:
        """Fetch many items by id → {item_id: item}."""
        out: dict[str, dict] = {}
        ids = list(dict.fromkeys(item_ids))
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            try:
                result = (
                    self.client.table("items").select("*").in_("item_id", chunk).execute()
                )
            except Exception as e:
                logger.error(f"Error fetching items: {e}")
                raise
            for row in result.data or []:
                out[row["item_id"]] = row
        return out

    def get_unsent_filtered(self, hours: int = 48, limit: int = 200) -> list[dict]:
        """Items that passed the filter but were never delivered (e.g. a run
        that failed mid-send), newest first within the last ``hours``. An item
        opened by hand has a message but no delivery time: not unsent."""
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        try:
            result = (
                self.client.table("items")
                .select("*")
                .eq("filtered", True)
                .is_("sent_to_telegram", "null")
                .is_("telegram_message_id", "null")
                .gte("fetched_at", since)
                .order("fetched_at", desc=True)
                .limit(limit)
                .execute()
            )
        except Exception as e:
            logger.error(f"Error loading unsent items: {e}")
            raise
        return result.data or []

    # ------------------------------------------------ newsletter_issues

    def get_newsletter_issue(self, email_key: str) -> Optional[dict]:
        """The saved extraction of one newsletter email, or None."""
        try:
            result = (
                self.client.table("newsletter_issues").select("*")
                .eq("email_key", email_key).limit(1).execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"Error getting newsletter issue: {e}")
            raise

    def save_newsletter_issue(self, record: dict) -> None:
        """Save an email's extraction (``email_key``, ``title``, ``kind``,
        ``essay_url``, ``entries``) before its items are scored."""
        try:
            self.client.table("newsletter_issues").upsert(record, on_conflict="email_key").execute()
        except Exception as e:
            logger.error(f"Error saving newsletter issue: {e}")
            raise

    def update_newsletter_issue(self, email_key: str, fields: dict) -> None:
        try:
            (
                self.client.table("newsletter_issues")
                .update({**fields, "updated_at": datetime.now(timezone.utc).isoformat()})
                .eq("email_key", email_key).execute()
            )
        except Exception as e:
            logger.error(f"Error updating newsletter issue: {e}")
            raise

    def delete_newsletter_issue(self, email_key: str) -> None:
        try:
            self.client.table("newsletter_issues").delete().eq("email_key", email_key).execute()
        except Exception as e:
            logger.error(f"Error deleting newsletter issue: {e}")
            raise

    def get_scored_ids(self, item_ids: list[str], chunk_size: int = 200) -> set[str]:
        """Return the subset of ``item_ids`` that already have a filter score.

        One ``IN`` query per chunk instead of one round trip per item.
        """
        scored: set[str] = set()
        ids = list(dict.fromkeys(item_ids))
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            try:
                result = (
                    self.client.table("items")
                    .select("item_id")
                    .in_("item_id", chunk)
                    .not_.is_("filter_score", "null")
                    .execute()
                )
            except Exception as e:
                logger.error(f"Error checking scored ids: {e}")
                raise
            scored.update(row["item_id"] for row in result.data or [])
        return scored

    def mark_item_sent(
        self, item_id: str, telegram_message_id: int, chat_id: int, replacement: bool = False,
    ) -> None:
        """Mark an item as sent to Telegram, as this message of this chat.

        ``replacement``: the message stands in for an earlier one, or the
        reader opened the item by hand, so the delivery time stays as it is
        (it places the item in its digest run, which "rest are meh" goes by)."""
        values = {"telegram_message_id": telegram_message_id, "telegram_chat_id": chat_id}
        if not replacement:
            values["sent_to_telegram"] = _now()
        try:
            self.client.table("items").update(values).eq("item_id", item_id).execute()
            logger.info(f"Marked item {item_id} as sent")
        except Exception as e:
            logger.error(f"Error marking item as sent: {e}")
            raise

    def get_item_by_message_id(self, telegram_message_id: int, chat_id: int) -> Optional[dict]:
        """Find the item that was sent as a given message of a given chat.
        Message ids restart in every chat, so the id alone can name an item
        sent long ago to another one. Errors propagate: a failed lookup is
        not "no item"."""
        result = (
            self.client.table("items")
            .select("*")
            .eq("telegram_message_id", telegram_message_id)
            .eq("telegram_chat_id", chat_id)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else None

    def search_items_text(self, query: str, limit: int = 20, domain: Optional[str] = None) -> list[dict]:
        """Case-insensitive substring search over item text/title (fallback search)."""
        try:
            q = (
                self.client.table("items")
                .select("*")
                .or_(f"text.ilike.%{query}%,title.ilike.%{query}%")
                .order("created_at", desc=True)
                .limit(limit)
            )
            if domain:
                q = q.eq("domain", domain)
            return q.execute().data or []
        except Exception as e:
            logger.error(f"Error searching items: {e}")
            return []

    # ============================================================== signals

    def save_signal(
        self,
        item_id: str,
        kind: str,
        value: Optional[str] = None,
        strength: int = 1,
        reason: Optional[str] = None,
        source: Optional[str] = None,
        telegram_message_id: Optional[int] = None,
        created_at: Optional[str] = None,
    ) -> dict:
        """Append a preference signal (vote / note / open) for an item."""
        record = {
            "item_id": item_id,
            "kind": kind,
            "value": value,
            "strength": strength,
            "reason": reason,
            "source": source,
            "telegram_message_id": telegram_message_id,
        }
        if created_at:
            record["created_at"] = created_at
        try:
            result = self.client.table("signals").insert(record).execute()
            logger.info(f"Saved signal {kind}={value} for item {item_id}")
            return result.data[0] if result.data else {}
        except Exception as e:
            logger.error(f"Error saving signal: {e}")
            raise

    def save_signals(self, records: list[dict]) -> int:
        """Bulk insert signals (used by imports). Records use save_signal's keys."""
        if not records:
            return 0
        try:
            result = self.client.table("signals").insert(records).execute()
            return len(result.data or [])
        except Exception as e:
            logger.error(f"Error saving signals: {e}")
            raise

    def _latest_vote_id(self, item_id: str) -> Optional[int]:
        latest = self.latest_vote(item_id)
        return latest["id"] if latest else None

    def latest_vote(self, item_id: str) -> Optional[dict]:
        """The vote row that counts for an item, or None."""
        sig = (
            self.client.table("signals")
            .select("id,value,strength,source,telegram_message_id")
            .eq("item_id", item_id)
            .eq("kind", "vote")
            .order("created_at", desc=True)
            .order("id", desc=True)  # same tiebreak as set_vote_reason_if_latest
            .limit(1)
            .execute()
        )
        return sig.data[0] if sig.data else None

    def update_latest_vote_reason(
        self,
        item_id: str,
        reason: str,
        expect_vote: Optional[str] = None,
        expect_strength: Optional[int] = None,
        expect_message_id: Optional[int] = None,
    ) -> bool:
        """Attach a reason to the most recent vote on an item.

        Each ``expect_*`` given must match that vote, so a reason proposed for
        an older vote never lands on a newer one. A given message id must
        match exactly: a row without one (e.g. written by the preference API)
        is not the vote the Telegram prompt was for.

        Returns:
            True if a matching vote existed and was updated.
        """
        try:
            sig = (
                self.client.table("signals")
                .select("id,value,strength,telegram_message_id")
                .eq("item_id", item_id)
                .eq("kind", "vote")
                .order("created_at", desc=True)
                .order("id", desc=True)  # same tiebreak as set_vote_reason_if_latest
                .limit(1)
                .execute()
            )
            if not sig.data:
                return False
            row = sig.data[0]
            if expect_vote is not None and row.get("value") != expect_vote:
                return False
            if expect_strength is not None and (row.get("strength") or 1) != expect_strength:
                return False
            if expect_message_id is not None and row.get("telegram_message_id") != expect_message_id:
                return False
            res = self.client.table("signals").update({"reason": reason}).eq("id", row["id"]).execute()
            return bool(res.data)  # empty if the row vanished since the select
        except Exception as e:
            logger.error(f"Error updating vote reason: {e}")
            raise

    def link_reason_prompt(self, signal_id: int, chat_id: int, prompt_message_id: int) -> None:
        """Record which Telegram reason prompt (chat, message) belongs to a vote row.
        Message ids are only unique within a chat, hence both."""
        self.client.table("signals").update(
            {"prompt_chat_id": chat_id, "prompt_message_id": prompt_message_id}
        ).eq("id", signal_id).eq("kind", "vote").execute()

    def get_vote_by_prompt(self, chat_id: int, prompt_message_id: int) -> Optional[dict]:
        """The vote row a reason prompt was linked to, or None (never linked,
        or the row was deleted). ``is_latest``: still the item's latest vote.
        Errors propagate: a failed lookup is not "no link"."""
        res = (
            self.client.table("signals")
            .select("id,item_id,value,strength,telegram_message_id")
            .eq("prompt_chat_id", chat_id)
            .eq("prompt_message_id", prompt_message_id)
            .eq("kind", "vote")
            .order("created_at", desc=True)
            .order("id", desc=True)  # same tiebreak as set_vote_reason_if_latest
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        row = dict(res.data[0])
        row["is_latest"] = self._latest_vote_id(row["item_id"]) == row["id"]
        return row

    def update_vote_reason(
        self, signal_id: int, reason: str, latest_for: Optional[str] = None,
    ) -> bool:
        """Attach a reason to one specific vote row. True if it still exists.

        With ``latest_for`` (an item id) the row must also still be that
        item's latest vote: a newer vote (from another process, e.g. the MCP
        server) supersedes the prompt the reason was typed into.
        """
        try:
            if latest_for is not None:
                # One conditional UPDATE server-side: a check here followed by
                # an update could be split by a newer vote.
                res = self.client.rpc("set_vote_reason_if_latest", {
                    "p_signal_id": signal_id, "p_item_id": latest_for, "p_reason": reason,
                }).execute()
                return res.data is True
            res = (
                self.client.table("signals").update({"reason": reason})
                .eq("id", signal_id).eq("kind", "vote").execute()
            )
            return bool(res.data)
        except Exception as e:
            logger.error(f"Error updating vote reason: {e}")
            raise

    def _delete_reaction_votes(
        self, item_id: str, message_id: int, before_id: Optional[int] = None,
    ) -> int:
        """Delete the votes emoji reactions on this message cast, and only
        those: button votes and reactions on other messages stay. With
        ``before_id``, only rows older than that one. Returns the count."""
        query = (
            self.client.table("signals").delete()
            .eq("item_id", item_id)
            .eq("kind", "vote")
            .eq("source", "reaction")
            .eq("telegram_message_id", message_id)
        )
        if before_id is not None:
            query = query.lt("id", before_id)
        return len(query.execute().data or [])

    def delete_replaced_reaction(self, item_id: str, message_id: int, new_id: int) -> None:
        """The reaction on this message changed and its new vote was saved as
        ``new_id``: drop what it expressed before."""
        self._delete_reaction_votes(item_id, message_id, before_id=new_id)

    def retract_reaction(self, item_id: str, message_id: int) -> dict:
        """Remove the vote the reaction on this message cast. Errors
        propagate: a failed delete is not "taken back".

        Returns:
            {"removed": rows deleted, "latest": the vote row that counts now, or None}
        """
        removed = self._delete_reaction_votes(item_id, message_id)
        logger.info(f"Reaction retracted for item {item_id}: {removed} vote(s) deleted")
        return {"removed": removed, "latest": self.latest_vote(item_id)}

    def get_recent_reasons(self, item_ids: list[str], limit: int = 20) -> list[dict]:
        """Confirmed reasons on the given items (for proposing new reasons)."""
        if not item_ids:
            return []
        try:
            result = (
                self.client.table("signals")
                .select("item_id,value,reason")
                .in_("item_id", item_ids)
                .eq("kind", "vote")
                .not_.is_("reason", "null")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return result.data or []
        except Exception as e:
            logger.error(f"Error loading reasons: {e}")
            return []

    def _vote_rows(self, page_size: int = 1000, select: str = "*") -> list[dict]:
        """All vote signals, oldest first (paginated past PostgREST's cap)."""
        rows: list[dict] = []
        offset = 0
        while True:
            result = (
                self.client.table("signals")
                .select(select)
                .eq("kind", "vote")
                .in_("value", ["up", "down", "skip"])
                .order("created_at")
                .order("id")  # imports share timestamps; keep page boundaries stable
                .range(offset, offset + page_size - 1)
                .execute()
            )
            page = result.data or []
            rows.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return rows

    def get_labeled_items(self, page_size: int = 1000) -> list[dict]:
        """All voted items joined with their content, for offline evaluation.

        Returns:
            Item dicts each carrying ``user_vote``, ``vote_strength``,
            ``vote_reason`` and ``voted_at``. The latest vote per item wins.
        """
        try:
            rows = self._vote_rows(
                page_size,
                select="item_id,value,strength,reason,created_at,items(*)",
            )
        except Exception as e:
            logger.error(f"Error loading labeled items: {e}")
            raise

        by_id: dict[str, dict] = {}
        for row in rows:  # oldest first, so later rows overwrite
            item = row.get("items")
            if not item:
                continue
            labeled = dict(item)
            labeled["user_vote"] = row["value"]
            labeled["vote_strength"] = row.get("strength", 1)
            labeled["vote_reason"] = row.get("reason")
            labeled["voted_at"] = row.get("created_at")
            by_id[labeled["item_id"]] = labeled
        return list(by_id.values())

    def get_signals_for_profile(self, limit: int = 4000, page_size: int = 1000) -> list[dict]:
        """Votes and notes with item text/domain, newest first, for profile compilation.

        Paginated: PostgREST caps a single response at 1000 rows regardless
        of ``limit``.
        """
        rows: list[dict] = []
        offset = 0
        try:
            while len(rows) < limit:
                size = min(page_size, limit - len(rows))
                result = (
                    self.client.table("signals")
                    .select("item_id,kind,value,strength,reason,created_at,items(text,title,author_username,domain,url,content_type)")
                    .in_("kind", ["vote", "note"])
                    .order("created_at", desc=True)
                    .order("id", desc=True)
                    .range(offset, offset + size - 1)
                    .execute()
                )
                page = result.data or []
                rows.extend(page)
                if len(page) < size:
                    break
                offset += size
            return rows
        except Exception as e:
            logger.error(f"Error loading signals for profile: {e}")
            raise

    def get_voted_ids(self, item_ids: list[str], chunk_size: int = 200, page_size: int = 1000) -> set[str]:
        """Subset of ``item_ids`` that already carry an explicit vote (up/down)."""
        return self.get_signal_item_ids(item_ids, kinds=["vote"], values=["up", "down"],
                                        chunk_size=chunk_size, page_size=page_size)

    def get_engaged_ids(self, item_ids: list[str], chunk_size: int = 200, page_size: int = 1000) -> set[str]:
        """Subset of ``item_ids`` the reader reacted to in any way: any vote
        (up, down or an earlier skip) or an open. Used for skip detection."""
        return self.get_signal_item_ids(item_ids, kinds=["vote", "open"], values=None,
                                        chunk_size=chunk_size, page_size=page_size)

    def get_signal_item_ids(
        self, item_ids: list[str], kinds: list[str], values: Optional[list[str]] = None,
        chunk_size: int = 200, page_size: int = 1000,
    ) -> set[str]:
        """Subset of ``item_ids`` with at least one signal of the given kinds
        (and values, when given).

        An item can have many signals, so each chunk is paginated past
        PostgREST's row cap.
        """
        found: set[str] = set()
        ids = list(dict.fromkeys(item_ids))
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            offset = 0
            while True:
                try:
                    query = (
                        self.client.table("signals")
                        .select("item_id")
                        .in_("kind", kinds)
                        .in_("item_id", chunk)
                    )
                    if values:
                        query = query.in_("value", values)
                    result = query.order("id").range(offset, offset + page_size - 1).execute()
                except Exception as e:
                    logger.error(f"Error checking signals for ids: {e}")
                    raise
                page = result.data or []
                found.update(row["item_id"] for row in page)
                if len(page) < page_size:
                    break
                offset += page_size
        return found

    def get_sent_items(self, since: str, until: str, page_size: int = 1000) -> list[dict]:
        """Items delivered to Telegram in [since, until] (ISO timestamps), oldest first.

        Returns only what skip detection needs: item_id, sent_to_telegram,
        telegram_message_id, exploration.
        """
        rows: list[dict] = []
        offset = 0
        while True:
            try:
                result = (
                    self.client.table("items")
                    .select("item_id,sent_to_telegram,telegram_message_id,exploration")
                    .gte("sent_to_telegram", since)
                    .lte("sent_to_telegram", until)
                    .order("sent_to_telegram")
                    .order("item_id")
                    .range(offset, offset + page_size - 1)
                    .execute()
                )
            except Exception as e:
                logger.error(f"Error loading sent items: {e}")
                raise
            page = result.data or []
            rows.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return rows

    RETWEETER_WEIGHT = 0.5  # curation credit for sharing a tweet you voted on

    @classmethod
    def _credited_authors(cls, item: dict) -> list[tuple[str, float]]:
        """(username, weight) pairs a vote on ``item`` counts towards.

        The original author gets full weight; whoever retweeted it gets
        ``RETWEETER_WEIGHT``. Handles both storage shapes: new rows are the
        original with ``raw_data.retweeted_by``; rows written before that are
        the retweet itself with ``raw_data.retweeted_from``.
        """
        author = (item.get("author_username") or "").lower()
        if not item.get("is_retweet"):
            return [(author, 1.0)]
        by = item.get("retweeted_by")
        if isinstance(by, dict) and by.get("author_username"):
            out = [(author, 1.0)]
            retweeter = by["author_username"].lower()
            if retweeter != author:
                out.append((retweeter, cls.RETWEETER_WEIGHT))
            return out
        frm = item.get("retweeted_from")
        out = [(author, cls.RETWEETER_WEIGHT)]
        if isinstance(frm, dict) and frm.get("author_username"):
            original = frm["author_username"].lower()
            if original != author:
                out.insert(0, (original, 1.0))
        return out

    def get_author_stats(self) -> list[dict]:
        """Aggregate author performance from votes (the latest one per item).

        Returns:
            List of author stat dicts sorted by weighted score desc, each with:
                - author_username, up, down, weighted_up, weighted_down,
                  weighted_score, avg_filter_score, total_votes, is_favorite, is_muted
        """
        try:
            rows = self._vote_rows(
                select=(
                    "id,item_id,value,strength,"
                    "items(author_username,is_retweet,filter_score,"
                    "retweeted_by:raw_data->retweeted_by,retweeted_from:raw_data->retweeted_from)"
                )
            )
        except Exception as e:
            logger.error(f"Error fetching votes for stats: {e}")
            raise

        favorites = set(self.get_favorite_authors())
        muted = set(self.get_muted_authors())

        # Oldest first, so later rows overwrite: a changed vote counts once
        latest = {row.get("item_id") or row.get("id"): row for row in rows}

        authors: dict[str, dict] = {}
        for row in latest.values():
            item = row.get("items")
            if not item or not item.get("author_username"):
                logger.warning(f"Orphaned vote (no item/author): signal id={row.get('id')}")
                continue

            for username, weight in self._credited_authors(item):
                entry = authors.setdefault(username, {
                    "author_username": username,
                    "up": 0,
                    "down": 0,
                    "weighted_up": 0.0,
                    "weighted_down": 0.0,
                    "filter_score_sum": 0.0,
                    "filter_score_count": 0,
                })
                if row["value"] == "up":
                    entry["up"] += 1
                    entry["weighted_up"] += weight
                elif row["value"] == "down":
                    entry["down"] += 1
                    entry["weighted_down"] += weight
                if item.get("filter_score") is not None:
                    entry["filter_score_sum"] += item["filter_score"]
                    entry["filter_score_count"] += 1

        stats = []
        for entry in authors.values():
            total_weighted = entry["weighted_up"] + entry["weighted_down"]
            weighted_score = entry["weighted_up"] / total_weighted if total_weighted > 0 else 0.0
            avg_filter = (
                entry["filter_score_sum"] / entry["filter_score_count"]
                if entry["filter_score_count"] > 0 else 0.0
            )
            stats.append({
                "author_username": entry["author_username"],
                "up": entry["up"],
                "down": entry["down"],
                "weighted_up": entry["weighted_up"],
                "weighted_down": entry["weighted_down"],
                "weighted_score": weighted_score,
                "avg_filter_score": avg_filter,
                "total_votes": entry["up"] + entry["down"],
                "is_favorite": entry["author_username"] in favorites,
                "is_muted": entry["author_username"] in muted,
            })

        stats.sort(key=lambda s: (-s["weighted_score"], -s["total_votes"]))
        return stats

    # ============================================================ profiles

    def save_profile(self, domain: str, content: str, stats: Optional[dict] = None) -> dict:
        """Store a new version of a compiled preference profile."""
        try:
            latest = (
                self.client.table("preference_profiles")
                .select("version")
                .eq("domain", domain)
                .order("version", desc=True)
                .limit(1)
                .execute()
            )
            version = (latest.data[0]["version"] + 1) if latest.data else 1
            result = self.client.table("preference_profiles").insert({
                "domain": domain,
                "version": version,
                "content": content,
                "stats": stats,
            }).execute()
            logger.info(f"Saved profile {domain} v{version}")
            return result.data[0] if result.data else {}
        except Exception as e:
            logger.error(f"Error saving profile: {e}")
            raise

    def get_latest_profiles(self) -> dict[str, dict]:
        """Latest version of every domain profile → {domain: row}.

        Paginated newest-first; one row per domain per week means the first
        page is normally enough, but the cap is never silently hit.
        """
        latest: dict[str, dict] = {}
        offset, page_size = 0, 1000
        try:
            while True:
                result = (
                    self.client.table("preference_profiles")
                    .select("*")
                    .order("version", desc=True)
                    .order("id", desc=True)
                    .range(offset, offset + page_size - 1)
                    .execute()
                )
                page = result.data or []
                for row in page:
                    latest.setdefault(row["domain"], row)  # first seen = highest version
                if len(page) < page_size:
                    break
                offset += page_size
        except Exception as e:
            logger.error(f"Error loading profiles: {e}")
            return latest or {}
        return latest

    # ============================================================= authors

    def save_favorite_author(self, username: str) -> dict:
        """Save an author as a favorite."""
        username = username.lower().lstrip("@")
        try:
            result = (
                self.client.table("favorite_authors")
                .upsert({"username": username}, on_conflict="username")
                .execute()
            )
            logger.info(f"Saved favorite author: @{username}")
            return result.data[0] if result.data else {}
        except Exception as e:
            logger.error(f"Error saving favorite author: {e}")
            raise

    def get_favorite_authors(self) -> list[str]:
        """Get list of favorite author usernames."""
        try:
            result = self.client.table("favorite_authors").select("username").execute()
            return [r["username"] for r in result.data]
        except Exception as e:
            logger.error(f"Error getting favorite authors: {e}")
            raise

    def is_favorite_author(self, username: str) -> bool:
        """Check if an author is a favorite."""
        username = username.lower().lstrip("@")
        try:
            result = (
                self.client.table("favorite_authors")
                .select("username")
                .eq("username", username)
                .execute()
            )
            return len(result.data) > 0
        except Exception as e:
            logger.error(f"Error checking favorite author: {e}")
            return False

    def remove_favorite_author(self, username: str) -> bool:
        """Remove an author from favorites → whether they were starred."""
        username = username.lower().lstrip("@")
        try:
            result = (
                self.client.table("favorite_authors").delete().eq("username", username).execute()
            )
            removed = bool(result.data)
            if removed:
                logger.info(f"Removed favorite author: @{username}")
            return removed
        except Exception as e:
            logger.error(f"Error removing favorite author: {e}")
            raise

    def save_muted_author(self, username: str) -> dict:
        """Save an author as muted."""
        username = username.lower().lstrip("@")
        try:
            result = (
                self.client.table("muted_authors")
                .upsert({"username": username}, on_conflict="username")
                .execute()
            )
            logger.info(f"Saved muted author: @{username}")
            return result.data[0] if result.data else {}
        except Exception as e:
            logger.error(f"Error saving muted author: {e}")
            raise

    def get_muted_authors(self) -> list[str]:
        """Get list of muted author usernames."""
        try:
            result = self.client.table("muted_authors").select("username").execute()
            return [r["username"] for r in result.data]
        except Exception as e:
            logger.error(f"Error getting muted authors: {e}")
            raise

    def is_muted_author(self, username: str) -> bool:
        """Check if an author is muted."""
        username = username.lower().lstrip("@")
        try:
            result = (
                self.client.table("muted_authors")
                .select("username")
                .eq("username", username)
                .execute()
            )
            return len(result.data) > 0
        except Exception as e:
            logger.error(f"Error checking muted author: {e}")
            return False

    def remove_muted_author(self, username: str) -> None:
        """Remove an author from muted list."""
        username = username.lower().lstrip("@")
        try:
            self.client.table("muted_authors").delete().eq("username", username).execute()
            logger.info(f"Removed muted author: @{username}")
        except Exception as e:
            logger.error(f"Error removing muted author: {e}")
            raise

    def toggle_favorite(self, username: str) -> str:
        """Toggle favorite status: muted → default, default/favorite → favorite."""
        username = username.lower().lstrip("@")
        if self.is_muted_author(username):
            self.remove_muted_author(username)
            logger.info(f"Unmuted @{username} → default")
            return "unmuted"
        self.save_favorite_author(username)
        logger.info(f"Favorited @{username}")
        return "favorited"

    def toggle_mute(self, username: str) -> str:
        """Toggle mute status: favorite → default, default/muted → muted."""
        username = username.lower().lstrip("@")
        if self.is_favorite_author(username):
            self.remove_favorite_author(username)
            logger.info(f"Unfavorited @{username} → default")
            return "unfavorited"
        self.save_muted_author(username)
        logger.info(f"Muted @{username}")
        return "muted"

    # ========================================================== embeddings

    def save_embedding(self, item_id: str, embedding: list[float]) -> None:
        """Upsert an item embedding."""
        try:
            self.client.table("item_embeddings").upsert(
                {"item_id": item_id, "embedding": embedding},
                on_conflict="item_id",
            ).execute()
            logger.info(f"Saved embedding for item {item_id}")
        except Exception as e:
            logger.error(f"Error saving embedding: {e}")
            raise

    def save_embeddings(self, embeddings: dict[str, list[float]]) -> int:
        """Bulk upsert embeddings → count saved."""
        if not embeddings:
            return 0
        records = [{"item_id": k, "embedding": v} for k, v in embeddings.items()]
        try:
            result = (
                self.client.table("item_embeddings")
                .upsert(records, on_conflict="item_id")
                .execute()
            )
            return len(result.data or [])
        except Exception as e:
            logger.error(f"Error saving embeddings: {e}")
            raise

    def find_similar_voted(self, embedding: list[float], limit: int = 5) -> list[dict]:
        """Nearest voted items by cosine similarity.

        Returns:
            List of dicts with item_id, text, author_username, domain, vote,
            strength, reason, similarity
        """
        try:
            result = self.client.rpc(
                "match_voted_items",
                {"query_embedding": embedding, "match_count": limit},
            ).execute()
            return result.data if result.data else []
        except Exception as e:
            logger.error(f"Error finding similar items: {e}")
            return []

    def get_embeddings(self, item_ids: list[str], chunk_size: int = 100) -> dict[str, list[float]]:
        """Read stored embedding vectors for the given ids (missing ids omitted)."""
        out: dict[str, list[float]] = {}
        ids = list(dict.fromkeys(item_ids))
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            try:
                result = (
                    self.client.table("item_embeddings")
                    .select("item_id,embedding")
                    .in_("item_id", chunk)
                    .execute()
                )
            except Exception as e:
                logger.error(f"Error reading embeddings: {e}")
                raise
            for row in result.data or []:
                vec = row.get("embedding")
                if isinstance(vec, str):  # PostgREST serialises vector as text
                    vec = json.loads(vec)
                if vec:
                    out[row["item_id"]] = vec
        return out

    def has_embedding(self, item_id: str) -> bool:
        """Check if an embedding exists for an item."""
        try:
            result = (
                self.client.table("item_embeddings")
                .select("item_id")
                .eq("item_id", item_id)
                .execute()
            )
            return len(result.data) > 0
        except Exception as e:
            logger.error(f"Error checking embedding: {e}")
            return False

    def get_voted_items_without_embeddings(self) -> list[dict]:
        """Voted items that still need an embedding (for backfill)."""
        try:
            rows = self._vote_rows(select="item_id,items(item_id,text,title)")
        except Exception as e:
            logger.error(f"Error loading voted items: {e}")
            raise
        items = {r["item_id"]: r["items"] for r in rows if r.get("items")}
        if not items:
            return []
        have = set(self.get_embeddings(list(items)).keys())
        return [it for iid, it in items.items() if iid not in have]

    # ============================================================= x users

    def get_x_users(
        self, user_ids: list[str], max_age_days: int = 30, chunk_size: int = 200
    ) -> dict[str, dict]:
        """Cached X authors updated within ``max_age_days`` → {user_id: {id, username, name}}."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
        ids = list(dict.fromkeys(str(i) for i in user_ids if i))
        out: dict[str, dict] = {}
        for i in range(0, len(ids), chunk_size):
            rows = (
                self.client.table("x_users")
                .select("user_id,username,name")
                .in_("user_id", ids[i : i + chunk_size])
                .gte("updated_at", cutoff)
                .execute()
            ).data or []
            for r in rows:
                out[r["user_id"]] = {"id": r["user_id"], "username": r["username"], "name": r["name"]}
        return out

    def get_x_users_by_username(
        self, usernames: list[str], max_age_days: int = 30
    ) -> dict[str, dict]:
        """Cached X authors by handle, updated within ``max_age_days`` →
        {lowercase username: {id, username, name}}. When a handle moved
        between accounts, the most recently confirmed row wins. Rows without
        a name are skipped: their handle was read from a post, not confirmed
        by X, and a starred author must not follow it to another account."""
        names = list(dict.fromkeys(u.lower().lstrip("@") for u in usernames if u))
        if not names:
            return {}
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
        rows = (
            self.client.table("x_users")
            .select("user_id,username,name")
            .in_("username_lc", names)
            .not_.is_("name", "null")
            .gte("updated_at", cutoff)
            .order("updated_at", desc=True)
            .execute()
        ).data or []
        out: dict[str, dict] = {}
        for r in rows:
            out.setdefault(
                r["username"].lower(),
                {"id": r["user_id"], "username": r["username"], "name": r["name"]},
            )
        return out

    def save_x_users(self, users: list[dict], overwrite: bool = True) -> None:
        """Upsert X authors ({id, username, name}) and stamp them fresh.

        ``overwrite=False`` only adds missing rows (ON CONFLICT DO NOTHING):
        a handle read from a post must not replace a name X confirmed, even
        an expired one or one saved meanwhile by another process."""
        records = [
            {"user_id": str(u["id"]), "username": u["username"], "name": u.get("name"), "updated_at": _now()}
            for u in users
            if u.get("id") and u.get("username")
        ]
        if records:
            self.client.table("x_users").upsert(
                records, on_conflict="user_id", ignore_duplicates=not overwrite
            ).execute()

    # =============================================================== feeds

    def save_feed(self, url: str, title: Optional[str] = None, site_url: Optional[str] = None) -> dict:
        """Subscribe to a feed (idempotent)."""
        record = {"url": url, "title": title, "site_url": site_url, "active": True}
        try:
            result = self.client.table("feeds").upsert(record, on_conflict="url").execute()
            logger.info(f"Saved feed {url}")
            return result.data[0] if result.data else record
        except Exception as e:
            logger.error(f"Error saving feed: {e}")
            raise

    def get_feeds(self, active_only: bool = True) -> list[dict]:
        """Subscribed feeds, oldest first."""
        try:
            q = self.client.table("feeds").select("*").order("added_at")
            if active_only:
                q = q.eq("active", True)
            return q.execute().data or []
        except Exception as e:
            logger.error(f"Error loading feeds: {e}")
            raise

    def remove_feed(self, url: str) -> None:
        try:
            self.client.table("feeds").delete().eq("url", url).execute()
            logger.info(f"Removed feed {url}")
        except Exception as e:
            logger.error(f"Error removing feed: {e}")
            raise

    def update_feed_state(self, url: str, error: Optional[str] = None) -> None:
        """Record a fetch attempt: clears or increments the error counter."""
        try:
            if error:
                current = self.client.table("feeds").select("error_count").eq("url", url).execute()
                count = (current.data[0]["error_count"] if current.data else 0) + 1
                patch = {"last_fetched_at": _now(), "last_error": error[:500], "error_count": count}
            else:
                patch = {"last_fetched_at": _now(), "last_error": None, "error_count": 0}
            self.client.table("feeds").update(patch).eq("url", url).execute()
        except Exception as e:
            logger.warning(f"Error updating feed state for {url}: {e}")

    # ============================================================ keywords

    def save_blocked_keyword(self, keyword: str) -> dict:
        """Save a keyword to the block list (whole-word, case-insensitive)."""
        keyword = keyword.strip().lower()
        if not keyword:
            raise ValueError("Keyword cannot be empty")
        try:
            result = (
                self.client.table("blocked_keywords")
                .upsert({"keyword": keyword}, on_conflict="keyword")
                .execute()
            )
            logger.info(f"Saved blocked keyword: '{keyword}'")
            return result.data[0] if result.data else {}
        except Exception as e:
            logger.error(f"Error saving blocked keyword: {e}")
            raise

    def get_blocked_keywords(self) -> list[str]:
        """Get all blocked keywords (lowercased)."""
        try:
            result = (
                self.client.table("blocked_keywords")
                .select("keyword")
                .order("keyword")
                .execute()
            )
            return [r["keyword"] for r in result.data]
        except Exception as e:
            logger.error(f"Error getting blocked keywords: {e}")
            raise

    def remove_blocked_keyword(self, keyword: str) -> None:
        """Remove a keyword from the block list."""
        keyword = keyword.strip().lower()
        try:
            self.client.table("blocked_keywords").delete().eq("keyword", keyword).execute()
            logger.info(f"Removed blocked keyword: '{keyword}'")
        except Exception as e:
            logger.error(f"Error removing blocked keyword: {e}")
            raise

    # =========================================================== error log

    def save_error_log(
        self,
        source: str,
        level: str,
        error_type: Optional[str],
        message: str,
    ) -> None:
        """Insert a single error log record.

        No internal logging calls: this is invoked from a logging handler,
        and calling `logger.*` here could loop back through the handler.
        """
        self.client.table("error_log").insert({
            "source": source,
            "level": level,
            "error_type": error_type,
            "message": message,
        }).execute()

    def get_error_logs_in_range(self, start: datetime, end: datetime) -> list[dict]:
        """Fetch error log rows between [start, end)."""
        try:
            result = (
                self.client.table("error_log")
                .select("*")
                .gte("logged_at", start.isoformat())
                .lt("logged_at", end.isoformat())
                .order("logged_at", desc=False)
                .execute()
            )
            return result.data or []
        except Exception as e:
            logger.error(f"Error fetching error logs: {e}")
            raise
