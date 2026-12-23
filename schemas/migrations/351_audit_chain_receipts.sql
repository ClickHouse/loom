-- The audit checkpoint chain also seals the read-receipt stream and is signed
-- (server/insights/domain/audit_chain.py). Each checkpoint gains the count and digest of
-- the window's receipt hashes in both receipt tables ('' = the stream not sealed, as every
-- row written before this file and by the previous build), the signed note over the
-- checkpoint ('' = unsigned), the id of the audit key that signed it, and the receipt
-- chain, a hash over its receipt seal and the newest receipt chain before it, which the
-- note signs so a later note vouches for every earlier receipt seal ('' = written by the
-- previous build). checkpoint_hash keeps its formula, so the previous build recounts and
-- chains a row this build sealed.
ALTER TABLE loom.audit_checkpoints
    ADD COLUMN IF NOT EXISTS `receipt_count` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `receipts_digest` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `note` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `key_id` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `receipts_chain` String DEFAULT '';

-- The removals a recount reads as lawful. Every receipt delete writes one marker per
-- receipt it removes, with the record's own time and hash, before the delete: `erased` for
-- an erasure, removal_id the erasure's saga id, and for an org's deletion, with an empty
-- removal_id; `revoked` for the purge of a rolling source whose credential was revoked,
-- removal_id the source's id and the time the revocation was learned. The verifier writes
-- one `expired` marker per stream as retention advances, whose record_ts covers every
-- window ending at or before it. A removed receipt's marker drops at drop_after, past the
-- longest receipt retention the setting accepts, so expiry covers its window first
-- whatever the retention; expired markers, and a row left at the default 0, never drop.
-- Deployment data: hashes, times and removal ids, no org, person or content.
CREATE TABLE IF NOT EXISTS loom.audit_removal_markers
(
    `stream` LowCardinality(String),
    `reason` LowCardinality(String),
    `record_ts` DateTime64(3, 'UTC'),
    `record_hash` String DEFAULT '',
    `removal_id` String DEFAULT '',
    `drop_after` DateTime DEFAULT toDateTime(0),
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(record_ts)
ORDER BY (stream, reason, record_ts, record_hash)
TTL drop_after DELETE WHERE reason IN ('erased', 'revoked') AND drop_after > toDateTime(0)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
