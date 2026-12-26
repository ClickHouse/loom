-- Each document index row carries its chunk's `created_at` and retention stamps, so the
-- index table and its staging table take the TTL of `loom.chunks` and expire a row with
-- its chunk (server/storage/retention_overrides.py). The staging table repeats the
-- columns in the same order, as `REPLACE PARTITION` requires
-- (tests/unit/test_vector_staging_structure.py).
--
-- A part written before this file reads `created_at` as the time of the read, and a
-- process below it writes the insert time: neither is the chunk's. This file's number is
-- the build's fleet mark (`IndexSpec.stamped_migration`): a namespace whose rows expire
-- and whose build began before every live process ran it is built again once, from its
-- chunks.
ALTER TABLE loom.chunk_vectors
    ADD COLUMN IF NOT EXISTS created_at DateTime DEFAULT now(),
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;

ALTER TABLE loom.chunk_vectors_staging
    ADD COLUMN IF NOT EXISTS created_at DateTime DEFAULT now(),
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;

-- A `MATERIALIZE TTL` on a vector index table, after a `MODIFY TTL` or from the retention
-- recalculation, records each part's expiry and leaves the rows to the next TTL merge,
-- rather than rewriting every part and building its graph again.
ALTER TABLE loom.chunk_vectors MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.chunk_vectors_staging MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.memory_vectors MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.memory_vectors_staging MODIFY SETTING materialize_ttl_recalculate_only = 1;

-- A staging table's merges write a part without its graph, so a TTL merge that rewrote a
-- built part would send the build back to materialize its graphs, or move a part with
-- none into the index table. Its TTL drops only a part whose every row expired; the rows
-- that expire during a build move in with their part, whose TTL the index table's merges
-- apply.
ALTER TABLE loom.chunk_vectors_staging MODIFY SETTING ttl_only_drop_parts = 1;
ALTER TABLE loom.memory_vectors_staging MODIFY SETTING ttl_only_drop_parts = 1;
