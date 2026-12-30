-- A bloom filter skip index on loom.memory's `memory_key`, for the reads by exact key that
-- name no identity (server/memory/store/reads.py rows_at_keys, usage.py newest_key_ids):
-- the sort key puts agent, user_id and session_id before the key, so such a read reads
-- every granule of the namespace that `memory_key_ngram` keeps, and that index keeps each
-- granule whose keys hold the key's 3-grams, as keys that differ only in a number do.
-- Each false positive adds a block of four granules to such a read, so the filter is sized
-- for 0.1% rather than the 1% of the table's other bloom filters
-- (docs/architecture/clickhouse.md, Text indexes and lexical search).
--
-- MATERIALIZE writes the index into the parts stored before this file: the table is
-- partitioned by month, so an old month's parts rarely merge again and would otherwise be
-- read whole. It reads the key column and writes each part's skip index file again, in a
-- time that grows with the table's rows; the runner waits for it. Both statements can run
-- again.
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS memory_key_bloom memory_key TYPE bloom_filter(0.001) GRANULARITY 4;

ALTER TABLE loom.memory MATERIALIZE INDEX memory_key_bloom;
