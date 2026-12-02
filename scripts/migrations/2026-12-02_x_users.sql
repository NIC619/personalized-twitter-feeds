-- X author cache: user id -> handle and display name.
--
-- Since 2026-11-23 X bills every author attached to a tweet response
-- ($0.01 per user returned by the author_id expansions), about 200 a day for
-- this feed. Fetches now ask only for tweets and resolve author ids here,
-- looking up on X only ids that are missing or older than 30 days. Starred
-- authors' handles are resolved to ids here too, instead of on every run.

CREATE TABLE IF NOT EXISTS public.x_users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    name TEXT,
    username_lc TEXT GENERATED ALWAYS AS (lower(username)) STORED,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_x_users_username_lc ON public.x_users(username_lc);
ALTER TABLE public.x_users ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_all" ON public.x_users;
CREATE POLICY "anon_all" ON public.x_users FOR ALL TO anon USING (true) WITH CHECK (true);
-- Hosted Supabase no longer exposes new public tables to the Data API by
-- default; the bot talks to Supabase with the anon key, like every table here.
GRANT SELECT, INSERT, UPDATE ON public.x_users TO anon, service_role;
