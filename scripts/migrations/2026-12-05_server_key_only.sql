-- Server-only access: the bot, scripts and MCP server use the secret
-- (service_role) key, which bypasses RLS. Nothing is reachable with the
-- public anon/publishable key any more.
--
-- ORDER MATTERS. Before running this:
--   1. Set SUPABASE_KEY to the secret key (Project Settings → API Keys →
--      "secret", sb_secret_..., or the legacy service_role JWT) in Railway
--      and in every local .env, and redeploy.
--   2. Confirm the bot works on the new key.
-- Running this while anything still uses the anon key breaks it.
--
-- Idempotent; safe to rerun.

-- 1. Drop every policy that opens a public table to anon / authenticated /
--    PUBLIC (the old "anon_all" policies, plus any legacy table's).
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT schemaname, tablename, policyname
        FROM pg_policies
        WHERE schemaname = 'public'
          AND roles && ARRAY['anon', 'authenticated', 'public']::name[]
    LOOP
        EXECUTE format('DROP POLICY %I ON %I.%I', r.policyname, r.schemaname, r.tablename);
    END LOOP;
END $$;

-- 2. RLS on for every public table (with no policies left, RLS denies
--    anon/authenticated even if a grant comes back later). Tables that
--    belong to an extension are skipped; a table the running role may not
--    alter (owned by supabase_admin on hosted Supabase) is reported, not
--    fatal: its grants are still revoked in step 3.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
          )
    LOOP
        BEGIN
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', r.relname);
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE WARNING 'RLS not enabled on public.% (not owned by %): check it by hand',
                r.relname, current_user;
        END;
    END LOOP;
END $$;

-- 3. Table, view and sequence grants: none for the public roles (PUBLIC
--    included: a grant to PUBLIC reaches anon too); explicit for the backend
--    (newer projects no longer grant service_role by default).
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO service_role;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO service_role;

-- 4. Our own routines (match_voted_items and any legacy functions or
--    procedures): not callable by the public roles. ON ROUTINE covers
--    functions, procedures and aggregates alike. Extension functions
--    (pgvector) are left alone.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT p.oid::regprocedure AS sig
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
          )
    LOOP
        EXECUTE format('REVOKE EXECUTE ON ROUTINE %s FROM PUBLIC, anon, authenticated', r.sig);
        EXECUTE format('GRANT EXECUTE ON ROUTINE %s TO service_role', r.sig);
    END LOOP;
END $$;

-- 5. Future objects created by the role running this (postgres in the SQL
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

-- Check (expect zero rows):
--   SELECT tablename, policyname, roles FROM pg_policies WHERE schemaname = 'public';
--   SELECT table_name, grantee, privilege_type FROM information_schema.role_table_grants
--    WHERE table_schema = 'public' AND grantee IN ('anon', 'authenticated');
