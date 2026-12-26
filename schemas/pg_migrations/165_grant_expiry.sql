-- A grant's expiry and reason on the grants' head, as on the ClickHouse table
-- (schemas/migrations/416_grant_expiry.sql): a grant ends at `expires_at` (NULL: never),
-- which every read that decides or lists liveness compares with now(); `reason` is the
-- admin's free text ('' for none).
ALTER TABLE loom.namespace_grants
    ADD COLUMN IF NOT EXISTS expires_at timestamptz(0),
    ADD COLUMN IF NOT EXISTS reason text NOT NULL DEFAULT '';
