-- A person kind's records are written only once every live replica runs this file
-- (`entity_kinds.ENTITY_PERSON_MIGRATION`), and so erases a person's entity records,
-- aliases, pairs and mention links and keeps a kept-out person's records from being
-- written again (docs/architecture/entity-identity.md#erasure). The index serves the user
-- erasure's count of the records written under a user id. No person-kind row exists
-- before the gate opens, so no older part needs it materialized.
ALTER TABLE loom.entity_records ADD INDEX IF NOT EXISTS idx_user user_id TYPE bloom_filter(0.01) GRANULARITY 4;
