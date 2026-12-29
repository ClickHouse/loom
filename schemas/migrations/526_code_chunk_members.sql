-- The chunks a branch of a repository holds when its chunk content lives once in the
-- repository's store (loom.code_repos.content_store names the store namespace).
-- One row per (branch, chunk): the branch's own lines, kind, doc rows and indexed commit
-- of a chunk whose content, vector and description are the store's rows of the same
-- chunk_id, under every model the store holds it for. `embedding_model` is always '':
-- a member row names a chunk whatever model it is embedded with, so a second model's
-- rows and a model switch need no member row of their own. A chunk the branch no longer
-- holds is a newer row with tombstoned_at set. A branch with rows of its own has rows here when its repository
-- holds it in the store too (it is not pinned or restricted), and none when it is.
CREATE TABLE IF NOT EXISTS loom.code_chunk_members
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `path` String,
    `chunk_id` UUID,
    `kind` Enum8('function' = 1, 'class_skeleton' = 2, 'comment_block' = 3, 'file_header' = 4, 'other' = 5) DEFAULT 'other',
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `doc_lines` Array(UInt32) DEFAULT [],
    `symbol_ids` Array(String) DEFAULT [],
    `indexed_commit` FixedString(40) DEFAULT '',
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `created_at` DateTime DEFAULT now(),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, embedding_model, path, chunk_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- The store a branch reads its chunk content from; '' for a branch with rows of its own.
-- `pinned`: the branch has rows of its own by choice (added with `pinned`, or given them by
-- `code.repo.pin`), so its repository does not hold it in the store; 0 for every other row,
-- an index from before this column included.
-- Additive: a pod of the previous build reads the table by column name and copies a row
-- whole, so it keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `content_store` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `pinned` UInt8 DEFAULT 0;
