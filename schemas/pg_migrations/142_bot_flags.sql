-- The flags and attributes of a bot under the Postgres authority (server/auth/bot_flags.py,
-- server/auth/pg_machines.py), as schemas/migrations/321_bot_flags.sql adds them in
-- ClickHouse. Every default reads as "no flag", so a row a build that does not know the
-- columns writes leaves the bot unflagged, which is its state before flags existed. The
-- narrowing flags are copied into the bot's tokens when they are minted; the other columns
-- are read from the row.
ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS read_only boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS grants_only boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS grants_only_max_role text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS acting_for text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS require_audience boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS delegation text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS public_client boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS client_id_url text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS redirect_uris text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS reads_as text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS audience_groups text[] NOT NULL DEFAULT '{}';
