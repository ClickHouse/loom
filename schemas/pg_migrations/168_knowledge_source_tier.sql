-- The Postgres half of schemas/migrations/424_knowledge_source_tier.sql under the Postgres
-- memory authority: a document source's environment tier and its override, as the
-- ClickHouse row stores them (server/knowledge/store/pg_sources.py).
ALTER TABLE loom.knowledge_sources
    ADD COLUMN IF NOT EXISTS tier text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS tier_override text NOT NULL DEFAULT '';
