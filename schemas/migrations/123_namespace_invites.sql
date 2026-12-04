-- Invitations to a namespace, for a person no account signs in as yet.
--
-- grants.invite writes one row per invitation: the role it gives, the email it was made
-- for and who made it. `recheck_maker` says the maker was admin there through their own
-- grant, which grants.accept_invite reads again: an invitation never outlasts its maker's
-- admin. The link it hands out carries a random secret; the row is keyed
-- by the secret's SHA-256 (`invite_id`), so a row read out of storage admits nobody.
-- grants.accept_invite writes the row again with `state = 'accepted'` and who accepted
-- it, grants.cancel_invite with `state = 'cancelled'`. An invitation lives for
-- `expires_at` (Unix seconds); the TTL drops the rows a week after that. A build before
-- this one never reads the table.
CREATE TABLE IF NOT EXISTS loom.namespace_invites
(
    org LowCardinality(String),
    namespace LowCardinality(String),
    invite_id String,
    email String DEFAULT '',
    role LowCardinality(String),
    created_by String,
    recheck_maker Bool DEFAULT true,
    created_at DateTime64(3, 'UTC'),
    expires_at UInt32,
    state LowCardinality(String) DEFAULT 'open',
    accepted_by String DEFAULT '',
    changed_at DateTime64(3, 'UTC'),
    version UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, invite_id)
TTL toDateTime(expires_at) + INTERVAL 7 DAY
SETTINGS non_replicated_deduplication_window = 1000;
