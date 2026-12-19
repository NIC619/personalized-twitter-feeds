# Railway Deployment

This project deploys as a single always-on **Web** service on Railway. One process runs the daily curation schedule and serves the Telegram bot **webhook** (via `asyncio.gather` in `main.py:run_scheduled`). Production uses webhooks (Telegram → Railway HTTPS) instead of long-polling because Railway's NAT drops idle polling sockets after a few hours of quiet, leaving the first button tap each day unresponsive.

## One-time setup

1. Push this repo to GitHub.
2. On [railway.app](https://railway.app), **New Project → Deploy from GitHub repo**. Select this repo.
3. In the service **Settings**:
   - **Start Command:** `python main.py --schedule`
   - **Networking:** enable a public HTTPS domain (Railway provides one like `app.up.railway.app`). This is the `WEBHOOK_URL` value.
   - Railway auto-detects Python via `requirements.txt` (nixpacks). If you want to pin Python, add a `.python-version` file (e.g. `3.11`).
4. Add environment variables (see below). **`WEBHOOK_URL` is required in production.**
5. First deploy runs automatically. Subsequent pushes to the tracked branch auto-redeploy.

## Environment variables

### Secrets (required)
| Var | Source |
|---|---|
| `TWITTER_API_KEY` | X developer portal |
| `TWITTER_API_SECRET` | X developer portal |
| `TWITTER_ACCESS_TOKEN` | X developer portal |
| `TWITTER_ACCESS_SECRET` | X developer portal |
| `TWITTER_BEARER_TOKEN` | X developer portal |
| `ANTHROPIC_API_KEY` | console.anthropic.com |
| `TELEGRAM_BOT_TOKEN` | @BotFather |
| `TELEGRAM_CHAT_ID` | your Telegram chat id |
| `TELEGRAM_OWNER_ID` | required if `TELEGRAM_CHAT_ID` is a group (the bot won't start otherwise): your user id, so other members can't command or vote. Not needed for a private chat. |
| `SUPABASE_URL` | Supabase project settings |
| `SUPABASE_KEY` | Supabase → Project Settings → API Keys → **secret** key (`sb_secret_...`, or the legacy `service_role` key). Never the anon/publishable key; the app refuses to start with one. |
| `OPENAI_API_KEY` | *Optional.* Required only if `RAG_ENABLED=true`. |
| `WEBHOOK_URL` | Public HTTPS base URL of this Railway service (e.g. `https://app.up.railway.app`). Required in production. |

`PORT` is injected by Railway automatically — don't set it yourself. Do **not** set `DEVELOPMENT_MODE` in production; leave it unset so the service uses webhooks.

### Tuning (all optional — defaults in `config/settings.py`)
- `SCHEDULE_HOUR` (default `9`)
- `SCHEDULE_TIMEZONE` (default `Asia/Taipei`) — IANA tz name; passed to the `schedule` library via `pytz`.
- `SCHEDULE_SKIP_WEEKDAYS` (default empty) — comma-separated weekday names to skip (e.g. `sunday` or `saturday,sunday`). Weekday is evaluated in `SCHEDULE_TIMEZONE`.
- `FETCH_HOURS`, `MAX_TWEETS`, `FILTER_THRESHOLD`
- `FAVORITE_THRESHOLD_OFFSET`, `MUTED_THRESHOLD_OFFSET`, `STARRED_AUTHOR_MAX_TWEETS`
- `RAG_ENABLED`, `EMBEDDING_MODEL`, `RAG_SIMILARITY_LIMIT` (neighbours per item)
- `EXPLORATION_PER_RUN`, `CLAUDE_MODEL`
- `FEED_MAX_ENTRIES_PER_RUN` (default `10`)
- `EMAIL_IMAP_HOST`, `EMAIL_IMAP_USER`, `EMAIL_IMAP_PASSWORD` (all three enable newsletter email ingestion), `EMAIL_IMAP_FOLDER` (default `INBOX`), `EMAIL_MAX_PER_RUN` (default `10`), `EMAIL_DELETE_PROCESSED` (default `false`)
- `PROFILE_SOURCE` (default `compiled`), `PROFILE_COMPILE_WEEKDAY` (default `sunday`, runs at `SCHEDULE_HOUR`:30)
- `REDIRECT_BASE_URL` (defaults to `WEBHOOK_URL`) — base for `/r/<item_id>` click-tracking links served by the bot's own HTTP server, which also serves the Telegram webhook at `/telegram` and `/health`
- Removed (ignored if still set): `CONTROL_PROMPT`, `AB_TEST_ENABLED`, `AB_TEST_EXPERIMENT_ID`, `AB_TEST_CHALLENGER_PROMPT`

### Timezone: `SCHEDULE_TIMEZONE` vs Railway's `TZ`

There are two separate timezone concerns — keep them in mind:

1. **Curation schedule time** — controlled by `SCHEDULE_TIMEZONE` (default `Asia/Taipei`). The code now passes this explicitly to the `schedule` library, so daily curation fires at `SCHEDULE_HOUR` in that IANA zone regardless of the container's clock. This is the one you almost certainly care about.
2. **Container local time** — controlled by Railway's `TZ` env var. Affects log timestamps and any `datetime.now()` calls without a tz. Railway containers default to **UTC**. If you want log timestamps to match your local clock, set `TZ=Asia/Taipei` (or whatever you prefer) as a Railway env var. This is cosmetic — it does **not** affect the curation schedule.

Recommended: set **both** to the same value to avoid confusion.

### Access control
- The bot only acts on updates from `TELEGRAM_CHAT_ID`. Commands, button taps, replies and reactions from any other chat are dropped before any handler runs (logged once per chat as `Ignoring updates from unauthorized chat …`). In a group chat, `TELEGRAM_OWNER_ID` is required so only you can act; the bot refuses to start without it.
- The webhook lives at `/telegram`. Telegram proves each request with the `X-Telegram-Bot-Api-Secret-Token` header; the secret is derived from `TELEGRAM_BOT_TOKEN`, so there is nothing extra to configure and rotating the token rotates it too. Requests without it get `403`. Deploys before December 2026 used the bot token as the URL path, which ends up in access logs: if any such log could have been read by someone else, rotate the token in @BotFather.

### Reactions
The webhook is registered with `allowed_updates=ALL_TYPES` so emoji reactions on sent items reach the bot. If you ever registered the webhook by hand, redeploying re-registers it with the right update types.

## Database migrations

Before deploying a version that needs new tables, run the matching file(s) in
`scripts/migrations/` in the Supabase SQL Editor, in date order. They are
idempotent. Phase 3 (`2026-10-31_phase3_items.sql`) creates `items`, `signals`,
`item_embeddings`, `preference_profiles` and copies the legacy tables into them;
the code only reads the new tables from that version on. Phase 4 (`2026-10-31_phase4_feeds.sql`) adds the `feeds` table.

`2026-12-05_reason_prompt_link.sql` adds `signals.prompt_chat_id` /
`prompt_message_id`, which tie each reason prompt to its exact vote row so ✅ /
✏️ / replies work after a restart. It also adds the server-only RPC
`set_vote_reason_if_latest`, which writes a recovered prompt's reason only if
that vote is still the item's latest (one conditional `UPDATE`). Run it **before** deploying that version:
a failed link lookup is treated as retryable (never a guess), so without the
columns every prompt recovered after a restart would answer "try again".

`2026-12-07_item_message_chat.sql` adds `items.telegram_chat_id`, so a reply or
reaction is never matched to an item sent to another chat under the same message
id. Run it **before** deploying that version: the bot writes the column when it
marks an item as sent, and an unmarked item is sent again by `--resend-unsent`.
Run it again after the deploy, to cover items the old version sent in between. It
stops without changing anything if the chat is ambiguous or message ids collide.

`2026-12-19_newsletter_issues.sql` adds `newsletter_issues`: each newsletter
email's extraction (digest or essay, its links) and delivery progress, saved before
anything is scored so a retry after a restart reuses it instead of asking the model
again. Rows are deleted once the email is acknowledged. Run it **before** deploying
that version: without the table every newsletter email stays unseen (retried each
run) until it exists. Server-only (secret key), like the other tables.

`2026-12-20_newsletter_issue_listing.sql` adds `newsletter_issues.scored_ids` /
`listed_ids`, so a digest's below-threshold list is never skipped when the process
stops between scoring and listing. Run it **before** deploying that version.

`2026-12-05_server_key_only.sql` removes all public (anon) access. Run it
**after** switching `SUPABASE_KEY` to the secret key everywhere (Railway, every
local `.env` used by scripts or the MCP server) and redeploying; running it
first takes the bot down until the key is switched.
It only changes objects in `public` that the running role owns (not an
extension's, not `supabase_admin`'s), then checks the result: it fails if anon
can still reach one of the app's objects, and prints a WARNING for anything
else in `public` anon can reach, for you to review.

## Operational notes

### Logs
- Railway captures stdout automatically — view in the service's **Deployments → Logs** tab.
- WARNING+ logs are persisted to Supabase table `error_log` via `src/error_logger.py`. Generate a monthly report locally with `python main.py --error-report 2026-04` or `--error-report last`.
- **`curator.log` is wiped on every redeploy.** The file is written to the container's ephemeral filesystem (`main.py:42`). Don't rely on it for history on Railway — use stdout logs + the Supabase `error_log` table instead. Restarts (OOM, crash, Railway maintenance) also reset the file. If you need durable file logs, attach a Railway volume or switch to a log drain.

### Restart / crash behavior
- Dedup is DB-backed (`scheduler.py:_filter_new_tweets`), so restarts **won't** cause re-sends of already-scored tweets.
- An initial curation runs once on process start (`main.py:run_scheduled`). If it fails, the exception is logged and the bot still starts — the scheduled 9am run is unaffected.
- The scheduled daily job runs via a concurrent scheduler loop (`DailyCurator.run_scheduled`) alongside the Telegram webhook server (or `telegram.run_polling()` in dev). Exceptions inside the scheduled job are caught and logged; they don't kill the bot.
- **In-memory Telegram conversation state** (feedback notes, newsletter section picker, block-keyword list selections) is lost on restart. If a restart happens mid-flow, the user just re-issues the command.

### Updating
Push to the tracked branch → Railway auto-redeploys. No manual steps. During the ~30–60s rollover, the bot is briefly offline; Telegram holds updates for 24h so nothing is lost.

### Costs
Expect ~$5/mo on Railway's usage-based pricing for a small always-on Python worker. API costs (Anthropic, OpenAI, Twitter, Supabase) are separate.

## Local dev vs Railway
- **Local:** set `DEVELOPMENT_MODE=true` in `.env`, then `python main.py --schedule`. The bot uses long-polling; no webhook URL needed.
- **Railway:** leave `DEVELOPMENT_MODE` unset (or `false`), set `WEBHOOK_URL` to the service's public HTTPS URL; same start command. Uses webhooks.
- Both read config via `pydantic-settings` in `config/settings.py`. The polling-vs-webhook choice is the only deployment-specific branch.
- **One delivery mechanism per bot token.** If you run local polling against the same bot that Railway has a webhook registered for, Telegram returns a Conflict error. Use a separate bot token for local dev, or manually `deleteWebhook` before running locally.
