-- The field classes a grant lets its subject read unmasked under the Postgres authority, as
-- schemas/migrations/389_grant_field_classes.sql adds them in ClickHouse
-- (server/core/field_classes.py). Existing grants list none.
ALTER TABLE loom.namespace_grants
    ADD COLUMN IF NOT EXISTS field_classes text[] NOT NULL DEFAULT '{}';
