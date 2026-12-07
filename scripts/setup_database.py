#!/usr/bin/env python3
"""Database setup script for the preference curator.

Prints the SQL for a FRESH install (items, signals, item_embeddings,
preference_profiles, authors, keywords, error log). Paste it into the
Supabase SQL Editor. The app must use the project's secret
(service_role) key: the schema grants nothing to the public anon key.

Existing deployments must NOT use this: run the files in
scripts/migrations/ in date order instead; they copy the legacy
tweets / feedback / tweet_embeddings tables into the new ones.
"""

SCHEMA_SQL = """-- Preference store schema (fresh install). Existing deployments: run the
-- files in scripts/migrations/ in date order instead.

CREATE EXTENSION IF NOT EXISTS vector;


-- ---------------------------------------------------------------- items
CREATE TABLE IF NOT EXISTS public.items (
    item_id TEXT PRIMARY KEY,                     -- tweet id, blog_<hash>, note_<hash>, ...
    source TEXT NOT NULL DEFAULT 'twitter',       -- twitter | blog | newsletter | rss | telegram | manual | import:<name>
    content_type TEXT NOT NULL DEFAULT 'tweet',   -- tweet | blog_post | note | video | ...
    url TEXT,
    title TEXT,
    author_username TEXT,
    author_name TEXT,
    text TEXT NOT NULL,
    created_at TIMESTAMPTZ,                       -- when the content was published
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metrics JSONB,
    raw_data JSONB,
    is_retweet BOOLEAN NOT NULL DEFAULT FALSE,
    domain TEXT,                                  -- LLM-assigned topic domain
    filtered BOOLEAN NOT NULL DEFAULT FALSE,
    filter_score FLOAT,
    filter_reason TEXT,
    exploration BOOLEAN NOT NULL DEFAULT FALSE,
    sent_to_telegram TIMESTAMPTZ,
    telegram_message_id BIGINT,
    telegram_chat_id BIGINT                       -- message ids are only unique within a chat
);
CREATE INDEX IF NOT EXISTS idx_items_created_at ON public.items(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_sent ON public.items(sent_to_telegram);
CREATE INDEX IF NOT EXISTS idx_items_message ON public.items(telegram_message_id);
CREATE INDEX IF NOT EXISTS idx_items_domain ON public.items(domain);
CREATE INDEX IF NOT EXISTS idx_items_source ON public.items(source);
CREATE INDEX IF NOT EXISTS idx_items_url ON public.items(url);
CREATE INDEX IF NOT EXISTS idx_items_scored ON public.items(filter_score) WHERE filter_score IS NOT NULL;
ALTER TABLE public.items ENABLE ROW LEVEL SECURITY;

-- ------------------------------------------------------------- signals
CREATE TABLE IF NOT EXISTS public.signals (
    id BIGSERIAL PRIMARY KEY,
    item_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    value TEXT,
    strength SMALLINT NOT NULL DEFAULT 1,
    reason TEXT,
    source TEXT,
    telegram_message_id BIGINT,
    prompt_chat_id BIGINT,                        -- vote's reason prompt (restart recovery):
    prompt_message_id BIGINT,                     --   chat + message id
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_signals_item ON public.signals(item_id);
CREATE INDEX IF NOT EXISTS idx_signals_prompt ON public.signals(prompt_chat_id, prompt_message_id) WHERE prompt_message_id IS NOT NULL;

-- Reason for a recovered prompt: one conditional UPDATE, so the "still the
-- item's latest vote" check and the write can't be split by a newer vote
-- (deterministic latest: created_at, then id). Zero rows → stale prompt.
-- Server-only: callable by service_role alone.
CREATE OR REPLACE FUNCTION public.set_vote_reason_if_latest(
    p_signal_id bigint, p_item_id text, p_reason text
)
RETURNS boolean
LANGUAGE sql
AS $$
    WITH updated AS (
        UPDATE public.signals s
        SET reason = p_reason
        WHERE s.id = p_signal_id
          AND s.kind = 'vote'
          AND s.item_id = p_item_id
          AND s.id = (
              SELECT l.id FROM public.signals l
              WHERE l.item_id = p_item_id AND l.kind = 'vote'
              ORDER BY l.created_at DESC, l.id DESC
              LIMIT 1
          )
        RETURNING s.id
    )
    SELECT EXISTS (SELECT 1 FROM updated);
$$;
REVOKE EXECUTE ON FUNCTION public.set_vote_reason_if_latest(bigint, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.set_vote_reason_if_latest(bigint, text, text) TO service_role;
CREATE INDEX IF NOT EXISTS idx_signals_kind_created ON public.signals(kind, created_at DESC);
ALTER TABLE public.signals ENABLE ROW LEVEL SECURITY;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'signals_item_fk') THEN
        ALTER TABLE public.signals
            ADD CONSTRAINT signals_item_fk FOREIGN KEY (item_id)
            REFERENCES public.items(item_id) ON DELETE CASCADE;
    END IF;
END $$;

-- ----------------------------------------------------- item_embeddings
CREATE TABLE IF NOT EXISTS public.item_embeddings (
    item_id TEXT PRIMARY KEY REFERENCES public.items(item_id) ON DELETE CASCADE,
    embedding vector(1536) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_item_embeddings ON public.item_embeddings
    USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);
ALTER TABLE public.item_embeddings ENABLE ROW LEVEL SECURITY;

-- -------------------------------------------------- preference_profiles
CREATE TABLE IF NOT EXISTS public.preference_profiles (
    id BIGSERIAL PRIMARY KEY,
    domain TEXT NOT NULL,                 -- 'overall' or a topic domain
    version INTEGER NOT NULL,
    content TEXT NOT NULL,                -- markdown
    stats JSONB,                          -- counts used to build it
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (domain, version)
);
CREATE INDEX IF NOT EXISTS idx_profiles_domain_version ON public.preference_profiles(domain, version DESC);
ALTER TABLE public.preference_profiles ENABLE ROW LEVEL SECURITY;

-- ------------------------------------------------------- similarity RPC
-- Nearest voted items: each item's latest vote (strength, reason) + similarity.
CREATE OR REPLACE FUNCTION match_voted_items(
    query_embedding vector(1536),
    match_count int DEFAULT 5
)
RETURNS TABLE (
    item_id text,
    text text,
    author_username text,
    domain text,
    vote text,
    strength smallint,
    reason text,
    similarity float
)
LANGUAGE sql STABLE
AS $$
    WITH latest_vote AS (
        SELECT DISTINCT ON (s.item_id) s.item_id, s.value, s.strength, s.reason
        FROM public.signals s
        WHERE s.kind = 'vote' AND s.value IN ('up', 'down', 'skip')
        ORDER BY s.item_id, s.created_at DESC
    )
    SELECT
        i.item_id,
        i.text,
        i.author_username,
        i.domain,
        lv.value AS vote,
        lv.strength,
        lv.reason,
        1 - (e.embedding <=> query_embedding) AS similarity
    FROM public.item_embeddings e
    JOIN public.items i ON i.item_id = e.item_id
    JOIN latest_vote lv ON lv.item_id = e.item_id
    ORDER BY e.embedding <=> query_embedding
    LIMIT match_count;
$$;

-- Latest vote per item as a view (handy for SQL exploration and the eval)
CREATE OR REPLACE VIEW public.item_votes
WITH (security_invoker = true) AS
SELECT DISTINCT ON (s.item_id)
    s.item_id, s.value AS vote, s.strength, s.reason, s.source, s.created_at AS voted_at
FROM public.signals s
WHERE s.kind = 'vote' AND s.value IN ('up', 'down', 'skip')
ORDER BY s.item_id, s.created_at DESC;

-- ------------------------------------------------------------ authors
CREATE TABLE IF NOT EXISTS public.favorite_authors (
    id BIGSERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,   -- lowercase, without @
    added_at TIMESTAMPTZ DEFAULT NOW(),
    notes TEXT
);
CREATE TABLE IF NOT EXISTS public.muted_authors (
    id BIGSERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    added_at TIMESTAMPTZ DEFAULT NOW(),
    notes TEXT
);
ALTER TABLE public.favorite_authors ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.muted_authors ENABLE ROW LEVEL SECURITY;

-- X author cache (id -> handle/name), so fetches skip billed user expansions
CREATE TABLE IF NOT EXISTS public.x_users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    name TEXT,
    username_lc TEXT GENERATED ALWAYS AS (lower(username)) STORED,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_x_users_username_lc ON public.x_users(username_lc);
ALTER TABLE public.x_users ENABLE ROW LEVEL SECURITY;

-- ------------------------------------------------------------ keywords
CREATE TABLE IF NOT EXISTS public.blocked_keywords (
    keyword TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE public.blocked_keywords ENABLE ROW LEVEL SECURITY;

-- ----------------------------------------------------------- error log
CREATE TABLE IF NOT EXISTS public.error_log (
    id BIGSERIAL PRIMARY KEY,
    logged_at TIMESTAMPTZ DEFAULT NOW(),
    source TEXT NOT NULL,
    level TEXT NOT NULL,
    error_type TEXT,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_error_log_logged_at ON public.error_log(logged_at DESC);
CREATE INDEX IF NOT EXISTS idx_error_log_level ON public.error_log(level);
ALTER TABLE public.error_log ENABLE ROW LEVEL SECURITY;

-- --------------------------------------------------------------- feeds
CREATE TABLE IF NOT EXISTS public.feeds (
    url TEXT PRIMARY KEY,
    title TEXT,
    site_url TEXT,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_fetched_at TIMESTAMPTZ,
    last_error TEXT,
    error_count INTEGER NOT NULL DEFAULT 0
);
ALTER TABLE public.feeds ENABLE ROW LEVEL SECURITY;

-- -------------------------------------------------------------- access
-- Server-only: the app uses the secret (service_role) key, which bypasses
-- RLS. RLS stays on with no policies, so the public anon/publishable key
-- reaches nothing. Same block as migrations/2026-12-05_server_key_only.sql.
-- 1. Drop every policy on an app-owned table that opens it to anon /
--    authenticated / PUBLIC (the old "anon_all" policies, legacy ones too).
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT pol.polname, c.relname
        FROM pg_policy pol
        JOIN pg_class c ON c.oid = pol.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND pg_has_role(current_user, c.relowner, 'USAGE')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                          AND d.objid = c.oid AND d.deptype = 'e')
          AND (pol.polroles @> ARRAY[0::oid]  -- PUBLIC
               OR pol.polroles && ARRAY(SELECT oid FROM pg_roles
                                        WHERE rolname IN ('anon', 'authenticated')))
    LOOP
        EXECUTE format('DROP POLICY %I ON public.%I', r.polname, r.relname);
    END LOOP;
END $$;

-- 2. App-owned tables, views and sequences: RLS on for tables (with no
--    policies left it denies anon/authenticated even if a grant comes back
--    later), no grants for the public roles (PUBLIC included: it reaches anon
--    too), explicit grants for the backend (newer projects no longer give
--    service_role any by default).
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT c.relname, c.relkind
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
          AND pg_has_role(current_user, c.relowner, 'USAGE')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                          AND d.objid = c.oid AND d.deptype = 'e')
    LOOP
        IF r.relkind = 'S' THEN
            EXECUTE format('REVOKE ALL ON SEQUENCE public.%I FROM PUBLIC, anon, authenticated', r.relname);
            EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE public.%I TO service_role', r.relname);
        ELSE
            IF r.relkind IN ('r', 'p') THEN
                EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', r.relname);
            END IF;
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated', r.relname);
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO service_role', r.relname);
        END IF;
    END LOOP;
END $$;

-- 3. App-owned routines (match_voted_items and any legacy functions or
--    procedures): not callable by the public roles. ON ROUTINE covers
--    functions, procedures and aggregates alike.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT p.oid::regprocedure AS sig
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND pg_has_role(current_user, p.proowner, 'USAGE')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                          AND d.objid = p.oid AND d.deptype = 'e')
    LOOP
        EXECUTE format('REVOKE EXECUTE ON ROUTINE %s FROM PUBLIC, anon, authenticated', r.sig);
        EXECUTE format('GRANT EXECUTE ON ROUTINE %s TO service_role', r.sig);
    END LOOP;
END $$;

-- 4. Future objects created by the role running this (postgres in the SQL
--    editor) follow suit. PostgreSQL grants EXECUTE on every new function to
--    PUBLIC by a global default that a schema-scoped rule cannot remove, so
--    that one is revoked globally (no IN SCHEMA); service_role gets EXECUTE
--    back in public below. Consequence: functions of an extension installed
--    later *as postgres* need explicit GRANT EXECUTE to the roles that call
--    them (Supabase installs most extensions as supabase_admin, unaffected).
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC, anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC, anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO service_role;

-- 5. Verify effective access: has_*_privilege counts grants through PUBLIC
--    and inherited roles; every table privilege (MAINTAIN too on PG17+) and
--    column-level grants are checked. The app's own objects are named below,
--    so they count even if the running role doesn't own them (wrong role →
--    fail, not a warning). Any app object still reachable by
--    anon/authenticated fails the migration; anything else in public they
--    can reach (not ours to change) is listed as a WARNING to review by hand.
DO $$
DECLARE
    r record;
    leaks text := '';
    table_privs text := 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER';
    -- Every table/view the app has created (the sequences they own count too).
    app_relations text[] := ARRAY['items', 'signals', 'item_embeddings', 'preference_profiles',
                                  'feeds', 'x_users', 'blocked_keywords', 'error_log',
                                  'favorite_authors', 'muted_authors', 'item_votes'];
    app_routines text[] := ARRAY['match_voted_items', 'set_vote_reason_if_latest'];
BEGIN
    IF current_setting('server_version_num')::int >= 170000 THEN
        table_privs := table_privs || ', MAINTAIN';
    END IF;
    FOR r IN
        SELECT format('%s %s', CASE WHEN c.relkind = 'S' THEN 'sequence' ELSE 'relation' END, c.relname) AS what,
               c.relname = ANY(app_relations)
                 OR EXISTS (SELECT 1 FROM pg_depend d JOIN pg_class t ON t.oid = d.refobjid
                            WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                              AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
                              AND t.relnamespace = c.relnamespace AND t.relname = ANY(app_relations))
                 OR (pg_has_role(current_user, c.relowner, 'USAGE')
                     AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                                     AND d.objid = c.oid AND d.deptype = 'e')) AS ours,
               pg_get_userbyid(c.relowner) AS owner,
               role.name AS grantee
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN (VALUES ('anon'), ('authenticated')) AS role(name)
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
          AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role.name)
          AND CASE WHEN c.relkind = 'S'
                   THEN has_sequence_privilege(role.name, c.oid, 'USAGE, SELECT, UPDATE')
                   ELSE has_table_privilege(role.name, c.oid, table_privs)
                        OR has_any_column_privilege(role.name, c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')
              END
        UNION
        SELECT format('routine %s', p.oid::regprocedure),
               p.proname = ANY(app_routines)
                 OR (pg_has_role(current_user, p.proowner, 'USAGE')
                     AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                                     AND d.objid = p.oid AND d.deptype = 'e')),
               pg_get_userbyid(p.proowner),
               role.name
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        CROSS JOIN (VALUES ('anon'), ('authenticated')) AS role(name)
        WHERE n.nspname = 'public'
          AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role.name)
          AND has_function_privilege(role.name, p.oid, 'EXECUTE')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                          AND d.objid = p.oid AND d.deptype = 'e')
    LOOP
        IF r.ours THEN
            leaks := leaks || format(E'\n  %s (owner %s) reachable by %s', r.what, r.owner, r.grantee);
        ELSE
            RAISE WARNING 'public % (owned by %) is still reachable by %; not changed by this migration',
                r.what, r.owner, r.grantee;
        END IF;
    END LOOP;
    IF leaks <> '' THEN
        RAISE EXCEPTION 'App objects still reachable (run as their owner; check grants to roles anon/authenticated inherit):%', leaks;
    END IF;
END $$;
"""


def print_schema():
    """Print the schema SQL."""
    print("=" * 60)
    print("Preference Curator Database Schema (fresh install)")
    print("=" * 60)
    print()
    print("Copy and paste the following SQL into Supabase SQL Editor:")
    print()
    print("-" * 60)
    print(SCHEMA_SQL)
    print("-" * 60)
    print()
    print("After running the SQL:")
    print("1. Go to Supabase Dashboard > Table Editor")
    print("2. Verify tables exist: items, signals, item_embeddings, preference_profiles, feeds")
    print("3. Check that pgvector extension is enabled")
    print()
    print("Upgrading an existing deployment? Run scripts/migrations/*.sql in date order instead.")


def main():
    """Main entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Print the fresh-install database schema")
    parser.add_argument("--sql-only", action="store_true", help="Print SQL only, no additional output")
    args = parser.parse_args()

    if args.sql_only:
        print(SCHEMA_SQL)
    else:
        print_schema()


if __name__ == "__main__":
    main()
