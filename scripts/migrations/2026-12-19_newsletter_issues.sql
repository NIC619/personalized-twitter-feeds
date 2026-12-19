-- One row per newsletter email being processed: what its extraction found
-- and how far its delivery got.
--
-- An email is retried (left unseen) until everything it produced was
-- delivered. Retries used to re-run the LLM extraction after a restart, so
-- an issue read as an essay could come back as a digest (or the reverse), or
-- lose links: the items scored on the first attempt were then never sent.
-- Now the extraction is saved before anything is scored and every attempt
-- reuses it. The row is deleted once the email is acknowledged.
--
-- Run BEFORE deploying the version that uses it: without the table every
-- newsletter email fails to save its extraction and stays unseen (retried
-- on each run) until it exists. Idempotent.

CREATE TABLE IF NOT EXISTS public.newsletter_issues (
    email_key TEXT PRIMARY KEY,             -- Message-ID, else "uid:<host/folder>:<uidvalidity>:<uid>"
    title TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('digest', 'essay')),
    essay_url TEXT,                          -- the essay's item URL (kind = essay)
    entries JSONB NOT NULL DEFAULT '[]',     -- links: resolved (digest) / as extracted (essay)
    header_sent BOOLEAN NOT NULL DEFAULT FALSE,   -- essay header delivered
    essay_listed BOOLEAN NOT NULL DEFAULT FALSE,  -- below-threshold essay listed
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Server-only, like every app table since 2026-12-05_server_key_only.sql:
-- the bot uses the secret key, which bypasses RLS. No anon policy.
ALTER TABLE public.newsletter_issues ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.newsletter_issues FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.newsletter_issues TO service_role;
