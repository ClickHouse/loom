-- The key leg of the memory graph index (server/memory/domain/vector_index.py). A memory's
-- key vector (`memory_embeddings.memory_key_embedding`) is a row of its own beside its value
-- vector, told apart by `leg`, so one graph per scope proposes keys by either vector and the
-- many rows with no key vector take no index row. `leg` is a column and not a sort-key term:
-- the tables are plain MergeTree, so the sort key decides no merge, and a sort-key change
-- would be a rebuild. The staging table takes the column in the same file, as `REPLACE
-- PARTITION` requires its columns to match the graph table's.
--
-- This file's number is the key leg's fleet gate (`KEY_LEG_MIGRATION`) and the memory
-- index's migration and staging gate: no write sends a key row and no build moves on until
-- every live process runs it, since a build of the release before counts the key row as a
-- second row of its key.
ALTER TABLE loom.memory_vectors ADD COLUMN IF NOT EXISTS leg Enum8('value' = 1, 'key' = 2) DEFAULT 'value';
ALTER TABLE loom.memory_vectors_staging ADD COLUMN IF NOT EXISTS leg Enum8('value' = 1, 'key' = 2) DEFAULT 'value';

-- A build of the memory index that chose its own namespaces, the largest ones, wrote their
-- `method` rows as `hnsw` in its worker's name (`MEMORY_INDEX.actor`). Memory search reads
-- the graph of every namespace whose method is `hnsw`, so those namespaces would move to a
-- graph nobody chose: each such row gets a newer one saying `default`, which returns the
-- namespace to the memory class default, and the build then turns its index off and drops
-- its partitions. An admin's `hnsw` row carries the admin's actor and stays. A migration
-- runs once a deployment, so no row a later build writes in the worker's name is reset,
-- and a rerun finds no such row where the first run wrote one.
INSERT INTO loom.memory_vector_state (org, namespace, slot, value, actor)
SELECT org, namespace, slot, 'default', actor
FROM loom.memory_vector_state FINAL
WHERE slot = 'method' AND value = 'hnsw' AND actor = 'process:memory-vector-index';
