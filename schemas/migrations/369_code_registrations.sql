-- The registration facts of a code namespace's files: where a function is put in a table
-- or handed to a registry, and where code calls through one (the roles and their keys are
-- in server/code/domain/extract/registrations.py). A function reached only that way has no
-- caller in loom.code_edges.
--
-- A table of its own rather than rows in loom.code_edges: an edge counts in callers,
-- impact, test selection and risk, and these rows say only what the text states. No
-- earlier build reads or writes it (docs/architecture/rolling-upgrades.md).
--
-- One row per fact, key-diffed per file, a vanished one tombstoned, read with FINAL. The
-- `file` row of a path, whose key is empty, says which blob its facts were read from
-- (`symbol`) and under which rules (`facts_version`), so the files still to read are found
-- in one key range. The sort key leads with (key, role), so the two sides of a table meet
-- in one primary-key read; a read by function or by path rides its bloom filter. Names and
-- paths of the index, no memory content: code_index.purge deletes them with the namespace.
CREATE TABLE IF NOT EXISTS loom.code_registrations
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `key` String,
    `role` LowCardinality(String),
    `path` String,
    `line` UInt32 DEFAULT 0,
    `ordinal` UInt16 DEFAULT 0,
    `symbol` String DEFAULT '',
    `container` String DEFAULT '',
    `receiver` String DEFAULT '',
    `lang` LowCardinality(String) DEFAULT '',
    `facts_version` UInt16 DEFAULT 0,
    `indexed_commit` FixedString(40) DEFAULT '',
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX by_symbol symbol TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX by_path path TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, key, role, path, line, ordinal)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
