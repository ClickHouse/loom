-- The per-path completion evidence of a heal or a `--paths-file` repair
-- (server/code/store/index/files.py `set_repair_done`): one row per (org, namespace, path),
-- `head` the commit the repair finished at, `version` the clock the repair read right after
-- it wrote that path, which `rows_after_head` compares with a tombstone's own version. A
-- repair that ran to its end with no failed file writes a row for every path it reached,
-- whatever their number.
-- It lives in its own table because a build before this one lists every
-- `code_index_state` row of a namespace in `code.index_status`, and a row a path would
-- add there would show in that build's answer. That build never reads this table.
-- Index-derived paths and commit ids, no memory or session content; purged with the
-- namespace (`code_index.purge`).
CREATE TABLE IF NOT EXISTS loom.code_repair_done
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `path` String,
    `head` FixedString(40),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, path)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
