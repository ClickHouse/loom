-- A grant's expiry and the reason it was given. A grant ends at `expires_at` (NULL: never):
-- every read that decides or lists a grant's liveness compares it with now()
-- (`grant_sql.UNENDED_GRANT`), and nothing rewrites or deletes the row when it passes.
-- `reason` is free text from the admin who gave the grant ('' for none). Under the Postgres
-- authority the grants live in Postgres (pg_migrations/165_grant_expiry.sql) and these
-- columns keep the frozen rows' shape alike.
ALTER TABLE loom.namespace_grants
    ADD COLUMN IF NOT EXISTS expires_at Nullable(DateTime) DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS reason String DEFAULT '';
