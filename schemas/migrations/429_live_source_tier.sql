-- A live source's environment tier and its override
-- (docs/architecture/security.md#environment-tiers): `tier` is '', 'production', 'staging'
-- or 'development' ('' inherits the deployment's), and `tier_override` a namespace admin's
-- recorded reason to serve the source on a deployment of another tier, as JSON, '' for
-- none. Admin data, no memory content: a remove writes the removed row with the tier and
-- without the override, and a namespace erasure deletes the rows. Written once every
-- replica runs this file (`LIVE_TIER_MIGRATION` in server/live/app/registration_tiers.py).
ALTER TABLE loom.live_sources
    ADD COLUMN IF NOT EXISTS `tier` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `tier_override` String DEFAULT '';
