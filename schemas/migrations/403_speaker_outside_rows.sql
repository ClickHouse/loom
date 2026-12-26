-- The decisions and derived rows (documents, memories, shadow rows) a person (speaker)
-- erasure found quoting or naming the person outside its reach and left
-- (docs/architecture/speaker-erasure.md, "Copies left outside"): one row per row and per
-- erasure that left it, so two erasures leaving one row each keep their own person and
-- run hashes. A later preview of the person by an admin whose reach holds the row lists
-- it, and its confirmation judges it against `runs_sha256`, the keyed hashes of the
-- person's words the row held when it was left, then writes a new version with
-- `removed_by` set to its erasure id and both hash columns cleared, as nothing reads a
-- judged row's hashes.
--
-- Keys, bases, label set ids and org-salted hashes only, no text. A decision's or
-- memory's `row_key` holds its agent, user and session; the table has no agent, user or
-- session column, since no principal acts on a row. A user erasure deletes the rows whose
-- key names the user and a namespace erasure the namespace's rows
-- (speaker_outside_rows.delete), and the org's deletion every row. No TTL: a copy left
-- outside stays findable until a confirmation judges it, and a judged row stays, marked,
-- since a resume of the erasure that left it, or its replay after a restore, writes it
-- again at its first version, which only the mark outranks.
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
    -- a derived row's label set when it was left (0: unlabelled): a preview lists a row
    -- stored in a derived shadow only to a caller that reads every namespace of its label
    `label_set_id` UInt64 DEFAULT 0,
    -- person_hash (or a name's label hash) of each identifier of the leaving erasure
    `person_sha256` Array(String),
    -- keyed hashes of the person's words the row's texts held when it was left: its runs
    -- of QUOTE_RUN words from its own sources, and a decision's whole quotes of the
    -- person's turns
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
