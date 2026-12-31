-- A bloom filter skip index on loom.memory's `memory_key`, for the reads by exact key that
-- name no identity (server/memory/store/reads.py rows_at_keys, usage.py newest_key_ids):
-- the sort key puts agent, user_id and session_id before the key, so such a read reads
-- every granule of the namespace that `memory_key_ngram` keeps, and that index keeps each
-- granule whose keys hold the key's 3-grams, as keys that differ only in a number often do.
-- Each false positive adds a block of four granules to such a read, so the filter is sized
-- for 0.1% rather than the 1% of the table's other bloom filters
-- (docs/architecture/clickhouse.md, Text indexes and lexical search).
--
-- Metadata only: inserts and merges build the index into every new part. The parts stored
-- before this file stay without it, and are read as before, until the out-of-band build
-- writes it, a partition per mutation (docs/operations/upgrades.md, Exact key reads of
-- memory). A build here would hold every other mutation of the table, erasure included,
-- until it had rewritten every part.
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS memory_key_bloom memory_key TYPE bloom_filter(0.001) GRANULARITY 4;
