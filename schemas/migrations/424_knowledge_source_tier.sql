-- A document source's environment tier and its override
-- (docs/architecture/security.md#environment-tiers): `tier` is '', 'production', 'staging'
-- or 'development' ('' inherits the deployment's), and `tier_override` a namespace admin's
-- recorded reason to run the source on a deployment of another tier, as JSON, '' for none.
-- Admin data, no memory content; a retirement clears the override. Written once every
-- replica runs this file (`TIER_MIGRATION` in server/knowledge/domain/sources.py).
ALTER TABLE loom.knowledge_sources
    ADD COLUMN IF NOT EXISTS `tier` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `tier_override` String DEFAULT '';
