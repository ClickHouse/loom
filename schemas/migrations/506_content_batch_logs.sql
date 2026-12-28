-- The batch logs of the content writers (docs/architecture/content-writers.md).
--
-- loom.content_batch_logs: one row per batch a content namespace's writer runs, written and
-- acknowledged before the batch inserts anything on its shard, and one closing row per
-- epoch a writer ends. A batch row's payload holds every row the batch inserts, as
-- inserted and sealed where sealed, but its vector codes, which a restore recomputes; a
-- closing row's holds the withdrawn heads it wrote. The table lives on the cell's own
-- service, never on the shard it protects, since a shard's restore is its backup plus the
-- replay of these rows, read per (namespace, writer bucket) since a time in one statement.
-- Ids, not names: a batch holds many documents' rows, and each row in the payload keeps
-- its own identity tuple, as the shard row it replays does. Rows leave with their day's
-- part 8 days on (the 7-day backup window and a day), with no mutation; an org's deletion
-- and a namespace's erasure delete theirs by (org_id, ns_id), and a document's or a user's
-- erasure leaves them to the TTL.
CREATE TABLE IF NOT EXISTS loom.content_batch_logs
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `writer_bucket` UInt16,
    -- The batch's epoch above its number within the epoch, as its head rows carry it; a
    -- closing row's, the last batch of the epoch it ends.
    `head_version` UInt64,
    `kind` Enum8('batch' = 1, 'closing' = 2),
    -- A batch row: whether the writer's batch before it in the bucket reached its head
    -- insert. A closing row: whether the epoch's last batch did.
    `prev_landed` UInt8,
    `payload` String CODEC(ZSTD(3)),
    -- Set by the writer when it writes the row.
    `written_at` DateTime64(3)
)
ENGINE = MergeTree
PARTITION BY toDate(written_at)
ORDER BY (org_id, ns_id, writer_bucket, head_version, kind)
TTL toDateTime(written_at) + INTERVAL 8 DAY
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1;
