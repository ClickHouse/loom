-- The decisions and derived rows (documents, memories, shadow rows) a person (speaker)
-- erasure found quoting or naming the person outside its reach and left
-- (docs/architecture/speaker-erasure.md, "Copies left outside"): one row per row and per
-- erasure that left it, so two erasures leaving one row each keep their own person and
-- run hashes. A later preview of the person by an admin whose reach holds the row lists
-- it, and its confirmation judges it against `runs_sha256`, the keyed runs of the
-- person's words in the row's own sources as the leaving erasure read them, then writes
-- a new version with `removed_by` set to its erasure id.
--
-- Keys, bases and org-salted hashes only: no text and no clear identifier, and no agent,
-- user or session column, since no principal acts on a row. No TTL: a copy left outside
-- stays findable until a confirmation erases it. A namespace erasure deletes the
-- namespace's rows (speaker_outside_rows.delete), and the org's deletion every row.
CREATE TABLE IF NOT EXISTS loom.speaker_outside_rows
(
    `org` LowCardinality(String),
    -- the namespace whose admins hold the row: a shadow row's target namespace
    `namespace` LowCardinality(String),
    -- the row as the saga's items key it: a decision's key, a derived row's kind and key
    `row_key` String,
    -- the erasure that left it
    `erasure_id` UUID,
    -- decision | document | memory | shadow
    `kind` LowCardinality(String),
    -- quotes | names
    `basis` LowCardinality(String),
    -- person_hash (or a name's label hash) of each identifier of the leaving erasure
    `person_sha256` Array(String),
    -- the keyed QUOTE_RUN hashes of the person's words in the row's own sources
    `runs_sha256` Array(String),
    `recorded_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    -- the erasure that judged it since, '' while it stays findable
    `removed_by` String DEFAULT '',
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX person_bloom_idx person_sha256 TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, row_key, erasure_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
