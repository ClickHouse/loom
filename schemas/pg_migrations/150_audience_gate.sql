-- The Postgres head's half of schemas/migrations/347_audience_gate.sql: a live grant row
-- stored under the spelling `public` is the grant of an older account whose login handle
-- is `public`. It is revoked here, as grants.revoke revokes a row, so it opens nothing once
-- `public` is read as the public principal.
UPDATE loom.namespace_grants
SET revoked_at = date_trunc('second', now()), version = version + 1
WHERE lower(subject) = 'public' AND revoked_at IS NULL;
