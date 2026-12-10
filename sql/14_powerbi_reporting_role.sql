-- ===========================================================================
--  14_powerbi_reporting_role.sql — a dedicated, read-only Postgres role for
--  BI tools (Power BI, or anything else that connects over the native
--  Postgres protocol rather than through PostgREST) to use.
--  Incremental migration. Run in the Supabase SQL editor. Re-runnable.
--
--  Why a separate role rather than handing out the service_role key or the
--  direct superuser connection string: service_role BYPASSES RLS entirely,
--  so a BI tool connected with it could read (and with the wrong query,
--  write) absolutely everything in the database, including tables this
--  project deliberately keeps private from the public API (e.g.
--  aqua_auth_log — see sql/10_auth_log.sql's own comment on why that one
--  has no anon-read policy).
--
--  `powerbi_reader` has no privileges of its own at all — it's a LOGIN
--  role with no password set here (see below) that's simply made a MEMBER
--  of the existing `anon` role. Role membership means it automatically
--  inherits every GRANT anon already has AND satisfies every RLS policy
--  written `for select to anon` (same mechanism PostgREST's own anon-key
--  requests rely on) — so this role can see exactly what the public
--  dashboard's anon key can see, nothing more, nothing less, and nothing
--  here needs to duplicate or re-derive that access list by hand.
--
--  Password: deliberately NOT set in this file (never commit a real
--  secret). Run this once, then separately (not committed anywhere) run:
--      alter role powerbi_reader with password '<a real password you choose>';
--  in the SQL editor, and use that connection in Power BI Desktop.
-- ===========================================================================

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'powerbi_reader') then
    create role powerbi_reader with login;
  end if;
end
$$;

grant anon to powerbi_reader;
