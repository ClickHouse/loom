-- A person kind's records are written only once every live replica runs this file
-- (`entity_kinds.ENTITY_PERSON_MIGRATION`), and so erases a person's entity records,
-- aliases, pairs and mention links and keeps a kept-out person's records from being
-- written again (docs/architecture/entity-identity.md#erasure). The index serves the user
-- erasure's counts of the records written under a user id. Metadata only, with no
-- MATERIALIZE INDEX, which would be a mutation: inserts and merges write the index into
-- every new part, and a count reads a part written before this file whole until a merge
-- rewrites it (or scripts/ops/materialize_partitions.py builds it out of band).
ALTER TABLE loom.entity_records ADD INDEX IF NOT EXISTS idx_user user_id TYPE bloom_filter(0.01) GRANULARITY 4;
