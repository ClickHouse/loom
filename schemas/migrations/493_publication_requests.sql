-- Publication requests (docs/architecture/labels.md, "Publication requests"): a person
-- whose row was kept asks the people who could disclose it to a target to publish it there.
-- Each request names its holders and the version of the row it was opened on (the row's
-- memory_id under its label_set_id, with its content_sha256); a holder reads that version
-- alone while the request is open and every read checks the holder again. A state change
-- is a new version of the row: open, declined, published, withdrawn (the memory changed)
-- or gone. Reads by holder are served by holders_bloom, reads by row by memory_bloom. No
-- memory content.
CREATE TABLE IF NOT EXISTS loom.publication_requests
(
    `org` LowCardinality(String),
    `request_id` String,
    `namespace` String,
    `memory_id` UUID,
    `label_set_id` UInt64,
    `content_sha256` String,
    `target` String,
    `requester` String,
    `holders` Array(String),
    `state` LowCardinality(String),
    `opened_at` DateTime64(3),
    `closed_at` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX holders_bloom holders TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX memory_bloom memory_id TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, request_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
