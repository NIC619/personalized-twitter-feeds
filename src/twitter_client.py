"""X API v2 client for fetching timeline using official XDK."""

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from xdk import Client as XdkClient
from xdk.oauth1_auth import OAuth1

logger = logging.getLogger(__name__)

TWEET_FIELDS = [
    "created_at",
    "public_metrics",
    "entities",
    "author_id",
    "conversation_id",
    "referenced_tweets",
    "note_tweet",
]
# Referenced tweets (retweet originals, quotes, reply parents) still come
# expanded; their authors do not. X bills every user a response carries
# ($0.01 each since 2026-11-23), so authors are resolved by id through
# ``user_store``, then from handles the posts themselves carry
# (``_handles_in``), and looked up on X only when neither has them.
TWEET_EXPANSIONS = ["referenced_tweets.id"]
USER_FIELDS = ["username", "name"]
# Transient X failures worth a retry, and contained per batch / per author.
TRANSIENT_ERRORS = (
    requests.exceptions.HTTPError,
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
)

_STATUS_URL = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/(\w{1,15})/status/(\d+)(/(?:photo|video)/\d+)?/?(?:[?#].*)?",
    re.I | re.A,
)
_HANDLE = re.compile(r"\w{1,15}", re.A)


def _full_tweet_text(tweet: dict) -> str:
    """Return the fullest available text for a tweet (note_tweet preferred)."""
    note_tweet = tweet.get("note_tweet")
    if isinstance(note_tweet, dict):
        nt_text = note_tweet.get("text")
        if nt_text:
            return nt_text
    return tweet.get("text", "")


def _refs(tweet: dict) -> list[dict]:
    """A tweet's ``referenced_tweets`` as ``{"type", "id": str}``, dropping
    malformed entries (no type or id)."""
    out = []
    for ref in tweet.get("referenced_tweets") or []:
        if isinstance(ref, dict) and ref.get("type") and ref.get("id") is not None:
            out.append({"type": ref["type"], "id": str(ref["id"])})
    return out


def _first_ref(refs: list[dict], ref_type: str) -> Optional[dict]:
    return next((r for r in refs if r["type"] == ref_type), None)


def _subject(tweet: dict, ref_tweets_map: dict) -> dict:
    """The post ``_normalize_tweet`` records: a retweet's original when it
    was expanded, else the tweet itself."""
    rt = _first_ref(_refs(tweet), "retweeted")
    return ref_tweets_map.get(rt["id"], tweet) if rt else tweet


def _preview(subject: dict, ref_type: str, ref_tweets_map: dict) -> Optional[dict]:
    """The subject's first quoted / replied-to post, when it was expanded."""
    ref = _first_ref(_refs(subject), ref_type)
    return ref_tweets_map.get(ref["id"]) if ref else None


def _entity_list(post: dict, kind: str) -> list[dict]:
    entities = post.get("entities")
    values = entities.get(kind) if isinstance(entities, dict) else None
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def _handle_in_status_url(post: dict, item_id, own_media: bool = False) -> Optional[str]:
    """Handle in ``post``'s link to the status ``item_id``, if it has one.

    ``own_media`` accepts only the link X adds for an attachment: it carries
    a ``media_key`` and ends in ``/photo/N`` or ``/video/N``. A link a person
    typed has no ``media_key``.

    X also writes these links as ``/i/status/...`` and
    ``/<user id>/status/...``; neither names the author.
    """
    for url in _entity_list(post, "urls"):
        expanded = url.get("expanded_url")
        m = _STATUS_URL.fullmatch(expanded) if isinstance(expanded, str) else None
        if not m or m.group(2) != str(item_id):
            continue
        key = url.get("media_key")
        if own_media and not (isinstance(key, str) and key and m.group(3)):
            continue
        handle = m.group(1)
        if handle.lower() != "i" and not handle.isdigit():
            return handle
    return None


def _handles_in(posts, max_age_days: int) -> dict[str, str]:
    """{user_id: handle} that ``posts`` state about their authors and the
    people they mention, at no cost.

    Both sources are written by X and tied to an id: ``entities.mentions``
    (a retweet mentions the original's author, a reply its parent's) and the
    link X adds to a post for its own media. Posts older than
    ``max_age_days`` are ignored since their handles may have changed; among
    the rest the newest post wins.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    dated = []
    for post in posts:
        try:
            created = datetime.fromisoformat(str(post.get("created_at")).replace("Z", "+00:00"))
            if created >= cutoff:
                dated.append((created, post))
        except (ValueError, TypeError):  # missing, malformed or naive date
            continue
    out: dict[str, str] = {}
    for _, post in sorted(dated, key=lambda d: d[0]):
        for mention in _entity_list(post, "mentions"):
            uid, handle = mention.get("id"), mention.get("username")
            if isinstance(uid, (str, int)) and uid and isinstance(handle, str) and _HANDLE.fullmatch(handle):
                out[str(uid)] = handle
        own = _handle_in_status_url(post, post.get("id"), own_media=True)
        if own and post.get("author_id"):
            out[str(post["author_id"])] = own
    return out


def _quote_preview(tweet: dict) -> dict:
    """The quote preview of a normalized tweet."""
    return {
        "author_username": tweet["author_username"],
        "author_name": tweet.get("author_name") or tweet["author_username"],
        "text": tweet.get("text") or "",
        "item_id": str(tweet["item_id"]),
    }


def _display_name(user: dict) -> str:
    """Display name, or ``@handle`` for a user known only by handle."""
    return user.get("name") or f"@{user['username']}"


def _next_token(page) -> str | None:
    """``meta.next_token`` of an XDK response page (model or dict), or None."""
    meta = getattr(page, "meta", None)
    if isinstance(meta, dict):
        return meta.get("next_token")
    if hasattr(meta, "model_dump"):
        return meta.model_dump().get("next_token")
    return getattr(meta, "next_token", None)


class TwitterClient:
    """X API v2 client using OAuth 1.0a User Context via official XDK."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        access_token: str,
        access_secret: str,
        bearer_token: str,
        user_store=None,
        user_cache_days: int = 30,
    ):
        """Initialize XDK client with OAuth 1.0a credentials.

        Args:
            api_key: X API consumer key
            api_secret: X API consumer secret
            access_token: User's access token
            access_secret: User's access token secret
            bearer_token: App bearer token
            user_store: Optional author cache with ``get_x_users``,
                ``get_x_users_by_username`` and ``save_x_users``
                (``DatabaseClient``). Without it authors are still cached
                for the life of this client.
            user_cache_days: Re-look-up a cached author older than this,
                so renamed handles and display names catch up
        """
        self.user_store = user_store
        self.user_cache_days = user_cache_days
        self._users: dict[str, tuple[dict, float]] = {}  # id → (user, cached at)
        self._quote_previews: dict[str, dict] = {}  # tweet id → preview, for quotes X left out
        oauth1 = OAuth1(
            api_key=api_key,
            api_secret=api_secret,
            access_token=access_token,
            access_token_secret=access_secret,
            callback="http://localhost:8080/callback",
        )
        self.client = XdkClient(
            bearer_token=bearer_token,
            auth=oauth1,
        )
        # xdk does not pass a timeout to requests, so a dead connection can hang
        # indefinitely and block the caller (and any asyncio event loop it's on).
        # Inject a default (connect, read) timeout via session.request.
        _orig_request = self.client.session.request

        def _request_with_timeout(method, url, **kwargs):
            kwargs.setdefault("timeout", (10, 60))
            return _orig_request(method, url, **kwargs)

        self.client.session.request = _request_with_timeout
        # Resolve authenticated user ID (required for timeline endpoint)
        me = self.client.users.get_me()
        self.user_id = me.data["id"]
        logger.info("X client initialized (user_id=%s)", self.user_id)

    def fetch_timeline(
        self, max_results: int = 100, hours: int = 24
    ) -> list[dict]:
        """Fetch tweets from home timeline from past N hours.

        Args:
            max_results: Maximum tweets to fetch (default 100)
            hours: Look back period (default 24)

        Returns:
            List of normalized tweet objects
        """
        if max_results <= 0:
            # Any request would be billed, and X has no zero-size page.
            return []
        start_time = datetime.now(timezone.utc) - timedelta(hours=hours)

        tweets = []

        # Tweet fields to request
        tweet_fields = TWEET_FIELDS
        expansions = TWEET_EXPANSIONS

        # X bills every post a page returns, kept or not, so each page asks
        # only for the tweets still needed.
        for page in self._fetch_timeline_with_retry(
            max_results=min(100, max_results),
            start_time=self._format_time(start_time),
            tweet_fields=tweet_fields,
            expansions=expansions,
            page_size=lambda: max(1, min(100, max_results - len(tweets))),
        ):
            if not page.data:
                break

            ref_tweets_map = self._ref_tweets(page.includes)
            users = self._authors_for(page.data, ref_tweets_map, page.includes)

            # Process tweets
            for tweet in page.data:
                author = users.get(str(tweet.get("author_id")))
                if not author:
                    logger.warning("No author found for tweet %s", tweet.get("id"))
                    continue

                normalized = self._normalize_tweet(tweet, author, ref_tweets_map, users)
                tweets.append(normalized)

            if len(tweets) >= max_results:
                tweets = tweets[:max_results]
                break

        logger.info("Fetched %d tweets from timeline", len(tweets))
        return tweets

    def _fetch_timeline_with_retry(
        self,
        max_results: int,
        start_time: str,
        tweet_fields: list[str],
        expansions: list[str],
        page_size=None,
        max_retries: int = 3,
    ):
        """Yield timeline pages, one request per page.

        ``page_size()``, when given, is asked before each request for that
        page's ``max_results`` (else ``max_results``). Each page is retried
        with exponential backoff on transient errors; pages already yielded
        are never requested again.
        """
        token = None
        while True:
            size = page_size() if page_size else max_results
            page = None
            for attempt in range(max_retries):
                try:
                    # The XDK call paginates on its own; take its first page
                    # so the next request can ask for a different size.
                    page = next(iter(self.client.users.get_timeline(
                        id=self.user_id,
                        max_results=size,
                        start_time=start_time,
                        tweet_fields=tweet_fields,
                        expansions=expansions,
                        pagination_token=token,
                    )), None)
                    break
                except TRANSIENT_ERRORS as e:
                    if attempt < max_retries - 1:
                        wait_time = 2 ** (attempt + 1)
                        logger.warning(
                            "X API error (attempt %d): %s. Retrying in %ds...",
                            attempt + 1, e, wait_time,
                        )
                        time.sleep(wait_time)
                    else:
                        raise
            if page is None:
                return
            yield page
            token = _next_token(page)
            if not token:
                return

    def _normalize_tweet(
        self, tweet: dict, author: dict, referenced_tweets_map=None, users=None
    ) -> dict:
        """Normalize tweet data into standard format.

        Args:
            tweet: Tweet dict from XDK response
            author: User dict from XDK response includes
            referenced_tweets_map: Optional dict of item_id → tweet dicts
                from response.includes["tweets"]
            users: Optional dict of user_id → user dicts
                from response.includes["users"]

        Returns:
            Normalized tweet dictionary
        """
        referenced_tweets_map = referenced_tweets_map or {}
        users = users or {}

        referenced = _refs(tweet)
        is_retweet = any(ref["type"] == "retweeted" for ref in referenced)

        # A retweet is recorded as the ORIGINAL tweet (its id, author, text,
        # metrics), with the retweeter kept in ``retweeted_by``. Votes then
        # land on the content that was actually judged, and the retweeter is
        # credited separately. If the original is missing from includes we
        # fall back to the retweet itself with its "RT @user: ..." preview.
        retweeted_by = None
        subject, subject_author = tweet, author
        if is_retweet:
            for ref in referenced:
                if ref["type"] != "retweeted":
                    continue
                original = referenced_tweets_map.get(ref["id"])
                orig_author = users.get(str(original.get("author_id"))) if original else None
                # An original whose author could not be resolved is treated
                # like a missing one: an "unknown" author would break the URL
                # and misattribute votes.
                if original and orig_author:
                    subject = original
                    subject_author = orig_author
                    retweeted_by = {
                        "author_username": author["username"],
                        "author_name": _display_name(author),
                        "item_id": str(tweet["id"]),
                        "created_at": tweet.get("created_at"),
                    }
                break

        subject_refs = _refs(subject)
        quoted_tweet = None
        for ref in subject_refs:
            if ref["type"] != "quoted":
                continue
            ref_tweet = referenced_tweets_map.get(ref["id"])
            if ref_tweet:
                ref_author = users.get(str(ref_tweet.get("author_id")))
                quoted_tweet = {
                    "author_username": ref_author["username"] if ref_author else "unknown",
                    "author_name": _display_name(ref_author) if ref_author else "Unknown",
                    "text": _full_tweet_text(ref_tweet),
                    "item_id": str(ref_tweet["id"]),
                }
                self._quote_previews[quoted_tweet["item_id"]] = quoted_tweet
            break

        # The tweet this one replies to, when the API included it (it is
        # expanded alongside quoted/retweeted references). Only a preview:
        # the parent becomes an item of its own via fetch_tweets().
        reply_to = None
        for ref in subject_refs:
            if ref["type"] != "replied_to":
                continue
            parent = referenced_tweets_map.get(str(ref["id"]))
            if parent:
                parent_author = users.get(str(parent.get("author_id")))
                reply_to = {
                    "author_username": parent_author["username"] if parent_author else "unknown",
                    "author_name": _display_name(parent_author) if parent_author else "Unknown",
                    "text": _full_tweet_text(parent),
                    "item_id": str(parent["id"]),
                }
            break

        full_text = _full_tweet_text(subject)
        metrics = subject.get("public_metrics") or {}

        # Extract article info if present — check the subject first, then what it references
        article = self._extract_article(subject)
        if not article:
            for ref in subject_refs:
                if ref["type"] in ("quoted", "retweeted"):
                    ref_tweet = referenced_tweets_map.get(str(ref["id"]))
                    if ref_tweet:
                        article = self._extract_article(ref_tweet)
                        if article:
                            break

        created_at = subject.get("created_at")
        item_id = str(subject["id"])

        return {
            "item_id": item_id,
            "content_type": "tweet",
            "author_username": subject_author["username"],
            "author_name": _display_name(subject_author),
            "text": full_text,
            "created_at": created_at,
            "is_retweet": is_retweet,
            "quoted_tweet": quoted_tweet,
            "reply_to": reply_to,
            "retweeted_by": retweeted_by,
            "article": article,
            "metrics": {
                "likes": metrics.get("like_count", 0),
                "retweets": metrics.get("retweet_count", 0),
                "replies": metrics.get("reply_count", 0),
                "views": metrics.get("impression_count", 0),
            },
            "url": self.get_tweet_url(item_id, subject_author["username"]),
            "raw_data": {
                "id": item_id,
                "text": full_text,
                "author_id": str(subject.get("author_id", "")),
                "created_at": created_at,
                "entities": subject.get("entities"),
                "conversation_id": str(subject["conversation_id"]) if subject.get("conversation_id") else None,
                "referenced_tweets": [
                    {"type": ref["type"], "id": ref["id"]}
                    for ref in subject_refs
                ] if subject_refs else None,
                "retweeted_by": retweeted_by,
                "reply_to": reply_to,
            },
        }

    def fetch_user_tweets(
        self, usernames: list[str], max_per_user: int = 10, hours: int = 24
    ) -> list[dict]:
        """Fetch recent tweets from specific users' timelines.

        Args:
            usernames: List of X usernames to fetch tweets from
            max_per_user: Maximum tweets per user (default 10)
            hours: Look back period (default 24)

        Returns:
            List of normalized tweet objects from all users
        """
        start_time = datetime.now(timezone.utc) - timedelta(hours=hours)
        tweet_fields = TWEET_FIELDS
        expansions = TWEET_EXPANSIONS

        starred = self._resolve_usernames(usernames)

        all_tweets = []
        for username in usernames:
            try:
                user = starred.get(username.lower().lstrip("@"))
                if not user:
                    logger.warning("Could not resolve user: @%s", username)
                    continue
                user_id = user["id"]

                # Fetch user's recent tweets (first page only)
                count = 0
                for page in self._get_user_tweets_with_retry(
                    user_id=user_id,
                    max_results=max(max_per_user, 5),  # API minimum is 5
                    start_time=self._format_time(start_time),
                    tweet_fields=tweet_fields,
                    expansions=expansions,
                ):
                    if not page.data:
                        break

                    page_tweets = page.data[:max_per_user]
                    ref_tweets_map = self._ref_tweets(page.includes)
                    users = self._authors_for(page_tweets, ref_tweets_map, page.includes)

                    for tweet in page_tweets:
                        author = users.get(str(tweet.get("author_id")), user)
                        all_tweets.append(self._normalize_tweet(tweet, author, ref_tweets_map, users))
                        count += 1

                    break  # only need first page per user

                logger.info("Fetched %d tweets from @%s", count, username)

            except TRANSIENT_ERRORS as e:
                logger.error("Error fetching tweets for @%s: %s", username, e)
                continue

        logger.info(
            "Fetched %d total tweets from %d starred authors",
            len(all_tweets), len(usernames),
        )
        return all_tweets

    # ------------------------------------------------------------ authors

    @staticmethod
    def _ref_tweets(includes) -> dict[str, dict]:
        """Expanded referenced tweets of a response, by id."""
        if includes and "tweets" in includes:
            return {str(t["id"]): t for t in includes["tweets"]}
        return {}

    def _authors_for(self, tweets, ref_tweets_map: dict, includes=None, known=None) -> dict[str, dict]:
        """Authors of ``tweets`` and the tweets they reference → {user_id: user}.

        Users the response already carries (``includes["users"]``) and
        ``known`` are used as-is; the rest go through ``_resolve_users``,
        with the handles the posts state for free.

        The link to a quoted post also names its author, but a person can
        paste one with any handle in it. Such a handle is used only for
        quote previews in this response: never for a recorded author, and
        never cached.
        """
        given = {str(k): v for k, v in (known or {}).items()}
        if includes and "users" in includes:
            given.update({str(u["id"]): u for u in includes["users"]})
        tweets = tweets or []
        # Only authors the normalizer renders for ``tweets``: each one
        # looked up is billed, and a sliced page's includes still carry the
        # dropped posts' references.
        recorded, previewed = [], []
        quote_handles: dict[str, str] = {}
        for tweet in tweets:
            subject = _subject(tweet, ref_tweets_map)
            recorded += [tweet.get("author_id"), subject.get("author_id")]
            quoted = _preview(subject, "quoted", ref_tweets_map)
            parent = _preview(subject, "replied_to", ref_tweets_map)
            previewed += [p.get("author_id") for p in (quoted, parent) if p]
            handle = _handle_in_status_url(subject, quoted["id"]) if quoted else None
            if handle:
                quote_handles[str(quoted.get("author_id"))] = handle
        for uid in recorded:
            quote_handles.pop(str(uid), None)

        free = _handles_in([*tweets, *ref_tweets_map.values()], self.user_cache_days)
        return self._resolve_users(recorded + previewed, given, free, quote_handles)

    def _resolve_users(self, user_ids, known=None, free=None, unverified=None) -> dict[str, dict]:
        """{user_id: {id, username, name}} for ``user_ids``.

        Order: ``known``, users X confirmed in this client's memory,
        ``user_store`` (fresh entries only), ``free`` ({id: handle}, cached
        without a display name), handles remembered from earlier posts,
        ``unverified`` ({id: handle}, used once and not cached), then
        one batched X lookup per 100 still missing, which is written back to
        the store. Ids X cannot resolve (suspended, deleted) are absent and
        their tweets are skipped as before.
        """
        users = dict(known or {})
        want = [str(i) for i in dict.fromkeys(user_ids) if i and str(i) not in users]
        missing = []
        remembered = {}  # known only by handle: a fresh store row goes first
        oldest = time.monotonic() - self.user_cache_days * 86400
        for uid in want:
            hit = self._users.get(uid)
            fresh = hit is not None and hit[1] >= oldest
            if fresh and hit[0].get("name"):
                users[uid] = hit[0]
                continue
            if fresh:
                remembered[uid] = hit[0]
            missing.append(uid)

        if missing and self.user_store is not None:
            try:
                cached = self.user_store.get_x_users(missing, max_age_days=self.user_cache_days)
            except Exception as e:
                logger.warning("X user cache read failed, looking up on X: %s", e)
                cached = {}
            # Stamped now although the row may be older: at worst a name is
            # 2x the TTL old before this process looks it up again.
            now = time.monotonic()
            self._users.update({uid: (u, now) for uid, u in cached.items()})
            users.update(cached)
            missing = [uid for uid in missing if uid not in cached]

        from_posts = [
            {"id": uid, "username": free[uid], "name": None} for uid in missing if uid in (free or {})
        ]
        if from_posts:
            self._remember(from_posts, confirmed=False)
            users.update({u["id"]: u for u in from_posts})
            missing = [uid for uid in missing if uid not in users]

        for uid in missing:
            if uid in remembered:
                users[uid] = remembered[uid]
            elif uid in (unverified or {}):
                users[uid] = {"id": uid, "username": unverified[uid], "name": None}
        missing = [uid for uid in missing if uid not in users]
        if want:
            logger.info(
                "X authors: %d wanted, %d handles from posts, %d to look up",
                len(want), len(from_posts), len(missing),
            )

        if missing:
            fetched = self._lookup_users(missing)
            self._remember(fetched)
            users.update({u["id"]: u for u in fetched})
        return users

    def _resolve_usernames(self, usernames: list[str]) -> dict[str, dict]:
        """{lowercase handle: user} for ``usernames``: fresh store rows
        first, then one X lookup per 100 missing.

        Stars follow handles, as before this cache: once a row is past the
        TTL the handle is resolved again, so a handle taken over by another
        account is followed to it. A failed chunk is logged and its
        authors are skipped this run.
        """
        names = list(dict.fromkeys(u.lower().lstrip("@") for u in usernames if u))
        found: dict[str, dict] = {}
        if names and self.user_store is not None:
            try:
                found = self.user_store.get_x_users_by_username(
                    names, max_age_days=self.user_cache_days
                )
            except Exception as e:
                logger.warning("X user cache read failed, looking up on X: %s", e)
        missing = [n for n in names if n not in found]
        for i in range(0, len(missing), 100):
            chunk = missing[i : i + 100]
            try:
                response = self._with_retry(
                    lambda: self.client.users.get_by_usernames(usernames=chunk, user_fields=USER_FIELDS),
                    f"resolving {len(chunk)} handles",
                )
            except TRANSIENT_ERRORS as e:
                logger.error("Error resolving handles %s: %s", chunk, e)
                continue
            fetched = [self._user_record(u) for u in (getattr(response, "data", None) or [])]
            self._remember(fetched)
            found.update({u["username"].lower(): u for u in fetched})
        return found

    def _lookup_users(self, user_ids: list[str]) -> list[dict]:
        """Look up users by id on X (billed per user returned).

        Never raises: a chunk that still fails after retries is logged and
        only the posts whose author stayed unresolved are skipped (quote and
        reply previews fall back to "unknown"). Posts with cached authors,
        and earlier pages, are kept.
        """
        out: list[dict] = []
        chunks = [user_ids[i : i + 100] for i in range(0, len(user_ids), 100)]
        for chunk in chunks:
            try:
                response = self._with_retry(
                    lambda: self.client.users.get_by_ids(ids=chunk, user_fields=USER_FIELDS),
                    f"looking up {len(chunk)} users",
                )
            except TRANSIENT_ERRORS as e:
                logger.error("X user lookup failed for %d ids, their posts are skipped: %s", len(chunk), e)
                continue
            out += [self._user_record(u) for u in (getattr(response, "data", None) or [])]
        logger.info("Looked up %d of %d uncached X users", len(out), len(user_ids))
        return out

    @staticmethod
    def _user_record(user: dict) -> dict:
        return {"id": str(user["id"]), "username": user["username"], "name": user.get("name")}

    def _remember(self, users: list[dict], confirmed: bool = True) -> None:
        """Keep ``users`` in memory and write them to the store. Users not
        ``confirmed`` by X never replace a row the store already has."""
        if not users:
            return
        now = time.monotonic()
        self._users.update({u["id"]: (u, now) for u in users})
        if self.user_store is not None:
            try:
                self.user_store.save_x_users(users, overwrite=confirmed)
            except Exception as e:
                logger.warning("X user cache write failed: %s", e)

    @staticmethod
    def _with_retry(call, what: str, max_retries: int = 3):
        """Run ``call`` with exponential backoff on HTTP errors."""
        for attempt in range(max_retries):
            try:
                return call()
            except TRANSIENT_ERRORS as e:
                if attempt < max_retries - 1:
                    wait_time = 2 ** (attempt + 1)
                    logger.warning(
                        "X API error %s (attempt %d): %s. Retrying in %ds...",
                        what, attempt + 1, e, wait_time,
                    )
                    time.sleep(wait_time)
                else:
                    raise

    def _get_user_tweets_with_retry(
        self,
        user_id: str,
        max_results: int,
        start_time: str,
        tweet_fields: list[str],
        expansions: list[str],
        max_retries: int = 3,
    ):
        """Fetch user tweets with retry. Yields pages."""
        for attempt in range(max_retries):
            try:
                yield from self.client.users.get_posts(
                    id=user_id,
                    max_results=max_results,
                    start_time=start_time,
                    tweet_fields=tweet_fields,
                            expansions=expansions,
                )
                return
            except requests.exceptions.HTTPError as e:
                if attempt < max_retries - 1:
                    wait_time = 2 ** (attempt + 1)
                    logger.warning(
                        "Error fetching tweets for user %s (attempt %d): %s. Retrying in %ds...",
                        user_id, attempt + 1, e, wait_time,
                    )
                    time.sleep(wait_time)
                else:
                    raise

    def fetch_tweet(self, item_id: str, fill_quotes: bool = True) -> dict | None:
        """Fetch a single tweet by ID.

        Args:
            item_id: Tweet ID
            fill_quotes: Also fetch the quoted tweet if X left it out

        Returns:
            Normalized tweet dict, or None if not found
        """
        tweet_fields = TWEET_FIELDS
        expansions = TWEET_EXPANSIONS

        for attempt in range(3):
            try:
                response = self.client.posts.get_by_id(
                    id=item_id,
                    tweet_fields=tweet_fields,
                            expansions=expansions,
                )
                break
            except requests.exceptions.HTTPError as e:
                if attempt < 2:
                    wait_time = 2 ** (attempt + 1)
                    logger.warning(
                        "Error fetching tweet %s (attempt %d): %s. Retrying in %ds...",
                        item_id, attempt + 1, e, wait_time,
                    )
                    time.sleep(wait_time)
                else:
                    raise

        if not response or not response.data:
            return None

        tweet = response.data

        ref_tweets_map = self._ref_tweets(response.includes)
        users = self._authors_for([tweet], ref_tweets_map, response.includes)

        author = users.get(str(tweet.get("author_id")))
        if not author:
            logger.warning("No author found for tweet %s", item_id)
            return None

        normalized = self._normalize_tweet(tweet, author, ref_tweets_map, users)
        if fill_quotes:
            self.fill_missing_quotes([normalized])
        return normalized

    def fetch_tweets(self, item_ids: list[str], chunk_size: int = 100) -> list[dict]:
        """Fetch many tweets by id in batches (one API call per 100 ids).

        Deleted, protected or otherwise unavailable tweets are silently
        absent from the result.

        Returns:
            Normalized tweet dicts, in no particular order
        """
        tweet_fields = TWEET_FIELDS
        expansions = TWEET_EXPANSIONS

        ids = list(dict.fromkeys(str(i) for i in item_ids if i))
        out: list[dict] = []
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            response = None
            for attempt in range(3):
                try:
                    response = self.client.posts.get_by_ids(
                        ids=chunk,
                        tweet_fields=tweet_fields,
                                    expansions=expansions,
                    )
                    break
                except requests.exceptions.HTTPError as e:
                    if attempt < 2:
                        wait_time = 2 ** (attempt + 1)
                        logger.warning(
                            "Error fetching %d tweets (attempt %d): %s. Retrying in %ds...",
                            len(chunk), attempt + 1, e, wait_time,
                        )
                        time.sleep(wait_time)
                    else:
                        raise

            if not response or not response.data:
                continue

            ref_tweets_map = self._ref_tweets(response.includes)
            users = self._authors_for(response.data, ref_tweets_map, response.includes)

            for tweet in response.data:
                author = users.get(str(tweet.get("author_id")))
                if not author:
                    logger.warning("No author found for tweet %s", tweet.get("id"))
                    continue
                out.append(self._normalize_tweet(tweet, author, ref_tweets_map, users))

        logger.info("Fetched %d of %d requested tweets", len(out), len(ids))
        return out

    def fill_missing_quotes(self, tweets: list[dict]) -> None:
        """Attach the quoted tweet where X left it out.

        Expansions reach one level only: for a retweet of a quote tweet the
        response carries the original, but not the tweet the original
        quotes. Every X read is billed, so callers pass only the tweets they
        will show (the scheduler: after dedup and the blocklist), and a quote
        is looked up only if no preview of it is known already: from these
        tweets themselves, or from any response this client has normalized.
        """
        for t in tweets:  # a quoted tweet can be in the batch in its own right
            if t.get("content_type", "tweet") == "tweet" and t.get("item_id") and t.get("author_username"):
                self._quote_previews.setdefault(str(t["item_id"]), _quote_preview(t))
        missing: dict[str, list[dict]] = {}
        for t in tweets:
            if t.get("quoted_tweet"):
                continue
            refs = (t.get("raw_data") or {}).get("referenced_tweets") or []
            quoted = next((str(r["id"]) for r in refs if r.get("type") == "quoted" and r.get("id")), None)
            if not quoted:
                continue
            if quoted in self._quote_previews:
                t["quoted_tweet"] = dict(self._quote_previews[quoted])
            else:
                missing.setdefault(quoted, []).append(t)
        if not missing:
            return
        found = self._lookup_quote_previews(list(missing))
        for qid, preview in found.items():
            self._quote_previews[qid] = preview
            for t in missing.get(qid, []):
                t["quoted_tweet"] = dict(preview)
        logger.info("Filled %d of %d missing quoted tweets", len(found), len(missing))

    def _lookup_quote_previews(self, ids: list[str], chunk_size: int = 100) -> dict[str, dict]:
        """{id: quote preview} for ``ids``, one request per 100 and no
        expansions (only the post itself is billed). Authors go through
        ``_resolve_users`` (cache first); one that can't be resolved shows as
        "unknown", like any other preview. A failed chunk is logged and
        skipped; the other chunks are kept."""
        posts: list[dict] = []
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            try:
                response = self._with_retry(
                    lambda: self.client.posts.get_by_ids(ids=chunk, tweet_fields=TWEET_FIELDS),
                    f"fetching {len(chunk)} quoted tweets",
                )
            except Exception as e:
                logger.warning("Could not fetch %d quoted tweets: %s", len(chunk), e)
                continue
            posts += list(getattr(response, "data", None) or [])
        if not posts:
            return {}
        try:
            users = self._resolve_users(
                [p.get("author_id") for p in posts], free=_handles_in(posts, self.user_cache_days),
            )
        except Exception as e:
            logger.warning("Could not resolve quoted tweet authors: %s", e)
            users = {}
        out = {}
        for p in posts:
            author = users.get(str(p.get("author_id")))
            out[str(p["id"])] = {
                "author_username": author["username"] if author else "unknown",
                "author_name": _display_name(author) if author else "Unknown",
                "text": _full_tweet_text(p),
                "item_id": str(p["id"]),
            }
        return out

    def fetch_thread(self, item_id: str, max_tweets: int = 50) -> list[dict] | None:
        """Fetch a full thread by walking the reply chain backwards from a tweet.

        Starting from the given tweet, follows replied_to references upward
        until reaching the root tweet (no more replied_to references).

        Args:
            item_id: Tweet ID of the last tweet in the thread
            max_tweets: Safety cap to avoid runaway chains (default 50)

        Returns:
            List of normalized tweet dicts sorted chronologically (oldest first),
            or None if the starting tweet was not found
        """
        tweets = []
        current_id = item_id

        for _ in range(max_tweets):
            tweet = self.fetch_tweet(current_id, fill_quotes=False)
            if not tweet:
                if not tweets:
                    return None
                break

            tweets.append(tweet)

            # Look for replied_to reference to walk up the chain
            ref_tweets = tweet.get("raw_data", {}).get("referenced_tweets") or []
            parent_id = None
            for ref in ref_tweets:
                if ref["type"] == "replied_to":
                    parent_id = ref["id"]
                    break

            if not parent_id:
                break

            current_id = parent_id

        # Return in chronological order (oldest first)
        tweets.reverse()
        self.fill_missing_quotes(tweets)  # one batch for the whole thread
        return tweets

    @staticmethod
    def _extract_article(tweet: dict) -> dict | None:
        """Extract article info from a tweet dict if present."""
        article_data = tweet.get("article")
        if not article_data or not isinstance(article_data, dict):
            return None

        article_title = article_data.get("title")
        if not article_title:
            return None

        article_body = article_data.get("plain_text")
        article_url = None
        for url_entity in _entity_list(tweet, "urls"):
            expanded = url_entity.get("expanded_url") or url_entity.get("unwound_url")
            if isinstance(expanded, str) and "/article/" in expanded:
                article_url = expanded
                break

        return {
            "title": article_title,
            "url": article_url,
            "body": article_body,
        }

    @staticmethod
    def _format_time(dt: datetime) -> str:
        """Format datetime as RFC 3339 for X API (no microseconds, Z suffix)."""
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def get_tweet_url(item_id: str, username: str) -> str:
        """Generate tweet URL.

        Args:
            item_id: Tweet ID
            username: Author's username

        Returns:
            Full URL to the tweet
        """
        return f"https://twitter.com/{username}/status/{item_id}"
