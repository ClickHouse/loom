-- A person's consents to a bot reading as them (server/auth/consent.py). One row per
-- version of a consent: a revoke writes a version with `revoked = 1`, never a mutation, and
-- a renewal one with a later `expires_at` under the same `consent_id`. The hot read is a
-- person's live consent for a bot, a prefix of the key. The TTL clears versions a year past
-- their expiry: 365 days is the longest a consent lasts, and the audit log and the
-- governance journal keep the history. A user erasure deletes the consents the person gave,
-- approved or revoked, and a namespace erasure those whose newest version names the
-- namespace, each revoked first; of a consent narrowed since, only the older versions that
-- name it.
-- The consent link and the authorization page wait until every live process runs this
-- migration, so no process without the page sees a delegation sign-in.
CREATE TABLE IF NOT EXISTS loom.delegation_consents
(
    `org` LowCardinality(String),
    -- the bot's name in loom.machine_identities
    `bot_id` String,
    -- the person's subject
    `person_id` String,
    -- 32 hex characters
    `consent_id` String,
    `kind` LowCardinality(String) DEFAULT 'person',
    `group_name` String DEFAULT '',
    -- each namespace and the role the person approved on it, as the page showed them: the
    -- bot's role there, cut to what the person does there themself
    `ns_roles` Array(Tuple(String, String)),
    -- the audiences a token may be bound to; [] reads as the person alone
    `audiences` Array(String) DEFAULT [],
    `client_kind` LowCardinality(String) DEFAULT 'confidential',
    `granted_by` String,
    `granted_at` DateTime64(3),
    `expires_at` DateTime64(3),
    `revoked` UInt8 DEFAULT 0,
    `revoked_by` String DEFAULT '',
    `revoked_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, bot_id, person_id, consent_id)
TTL toDateTime(expires_at) + INTERVAL 365 DAY
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
