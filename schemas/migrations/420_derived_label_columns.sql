-- Derived rows that hold their own text carry the removals of the rows they were derived
-- from, and are read through the label scope (docs/architecture/labels.md, "Derived
-- rows"). A row derived from heads carries their removals and a `label_set_id` of 0, since
-- a derivation never reads a shadow row; an item's links, facets and derivation record
-- copy the owner head's label columns, its set id included. Neither column joins a sort
-- key, and no table here has a projection: each ALTER changes metadata only. A writer
-- sets them only once every live build runs this migration
-- (`label_scope.DERIVED_LABEL_MIGRATION`): an older build's rewrite of a row drops them.
ALTER TABLE loom.entity_summaries
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.entity_communities
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.conversation_threads
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
-- The link tables: a row derived from an item carries that item's label set and removals.
ALTER TABLE loom.item_links
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.item_link_ends
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.document_facets
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.item_derivations
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
-- The view carries both columns to each end of a link: its select list is the one
-- `317_item_links.sql` created, with the two appended.
ALTER TABLE loom.item_link_ends_mv MODIFY QUERY
SELECT org, e.1 AS end_key, relation,
       CAST(e.2, 'Enum8(\'out\' = 1, \'in\' = 2)') AS direction,
       namespace, owner_uri, asserter, e.3 AS other_key, e.4 AS end_address, e.5 AS other_address,
       basis, authority, authority_rule, attributes, valid_from, valid_to, asserted_revision,
       asserted_at, removed, removed_at, agent, user_id, session_id, actor, source_class, version,
       label_set_id, reach_removed
FROM loom.item_links
ARRAY JOIN [(from_key, 'out', to_key, from_address, to_address),
            (to_key, 'in', from_key, to_address, from_address)] AS e;
