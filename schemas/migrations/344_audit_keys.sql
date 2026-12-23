-- The audit-signing keys (server/core/audit_keys.py): one Ed25519 key per kid, its private
-- half sealed under the current seal root (purpose audit_key), its public half in the clear.
-- A key signs audit and journal notes from activate_at until retired_at; a retired key keeps
-- its private half for a day, so it can co-sign the note that records its rotation, and is
-- then written blank and its earlier versions deleted. Retired keys stay, so earlier notes
-- still verify. A few rows, read whole by every process; deployment-wide, no tenant data.
-- Once every live process runs this migration (secrets_at_rest.SEALING_MIGRATION), stored
-- values are sealed under the sealing root when one is configured.
CREATE TABLE IF NOT EXISTS loom.audit_keys
(
    `kid` String,
    `algorithm` LowCardinality(String) DEFAULT 'ed25519',
    `sealed_private` String,
    `public_key` String,
    `created_at` DateTime64(3) DEFAULT now64(3),
    `activate_at` DateTime64(3) DEFAULT now64(3),
    `retired_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY kid
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
