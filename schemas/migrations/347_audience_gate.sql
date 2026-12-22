-- This file raises the build's schema version past the first build that serves `audience`
-- on every content read, parses the `aud_principal` claim and reads `public` as the public
-- principal (AUDIENCE_MIGRATION in server/auth/reach.py). ops.capabilities reports
-- `audience: enforced` once every live process runs this version (machines.fleet_at):
-- before that, a replica of the previous build serves a read without narrowing it.
-- `public` has been a reserved subject since an earlier release, which writes no row under
-- it. A live row stored under that spelling is the grant of an older account whose login
-- handle is `public`: it gets a revoked version here, as grants.revoke appends one, and
-- opens nothing once `public` is read. schemas/pg_migrations/150_audience_gate.sql revokes
-- the same rows on the Postgres head.
INSERT INTO loom.namespace_grants
    (org, namespace, subject, role, granted_at, granted_by, revoked_at, version, status,
     pending_role, pending_since)
SELECT org, namespace, subject, role, granted_at, granted_by, now(), version + 1, status,
       pending_role, pending_since
FROM loom.namespace_grants FINAL
WHERE lowerUTF8(subject) = 'public' AND revoked_at IS NULL;
