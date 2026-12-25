-- The consent a public client's refresh token was issued under, as on the ClickHouse table
-- (schemas/migrations/421_oauth_state_consent.sql): set on a row of record type
-- `public_delegation_refresh` (server/auth/pg_oauth_store.py), '' on every other row.
ALTER TABLE loom.oauth_state ADD COLUMN IF NOT EXISTS consent_id text NOT NULL DEFAULT '';
