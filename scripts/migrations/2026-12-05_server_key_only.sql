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
-- Scope: objects in public that the running role owns (directly or through
-- a role whose privileges it inherits) and that are not part of an extension. Others (an
-- extension's tables, supabase_admin's objects) can't be changed by it and
-- are left alone; the last step lists any of them anon can still reach.
-- On app-owned objects the last step verifies the result and fails the
-- migration if anon/authenticated can still reach one.
--
-- Idempotent; safe to rerun.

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
                                  'favorite_authors', 'muted_authors', 'item_votes',
                                  'newsletter_issues'];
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
