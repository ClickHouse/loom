-- The key leg of the memory graph index (server/memory/domain/vector_index.py). A memory's
-- key vector (`memory_embeddings.memory_key_embedding`) is a row of its own beside its value
-- vector, told apart by `leg`, so one graph per scope proposes keys by either vector and the
-- many rows with no key vector take no index row. `leg` is a column and not a sort-key term:
-- the tables are plain MergeTree, so the sort key decides no merge, and a sort-key change
-- would be a rebuild. The staging table takes the column in the same file, as `REPLACE
-- PARTITION` requires its columns to match the graph table's.
--
-- This file's number is the key leg's fleet gate (`KEY_LEG_MIGRATION`): no key row is
-- written until every live process runs it, since a build of the release before counts the
-- key row as a second row of its key.
ALTER TABLE loom.memory_vectors ADD COLUMN IF NOT EXISTS leg Enum8('value' = 1, 'key' = 2) DEFAULT 'value';
ALTER TABLE loom.memory_vectors_staging ADD COLUMN IF NOT EXISTS leg Enum8('value' = 1, 'key' = 2) DEFAULT 'value';
