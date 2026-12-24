-- Which namespaces each run read (server/memory/store/run_reads.py), recorded before a reply
-- leaves, so a later write of the run can be labelled with what it was derived from. A row
-- is one entry of one run key: `kind` 'read' names a namespace read ('<namespace>' with its
-- incarnation) under the audience the read was made for; 'begin' names the family that
-- owns the run; 'parent' names, in `namespace`, the run key of the run it continues;
-- 'incomplete' marks a run whose reads could not all be recorded. A run key is
-- 'run:<run_id>' or, for a bot's token, 'tok:<token id>:<delegator>:<audience>'. A label
-- computation reads one run key, then its parents, then the token run, each one key range.
-- Duplicate rows are harmless: every read groups them.
--
-- `subjects` holds the lower-cased principals a user erasure matches (the end user, the
-- actor, the family and each part of the principal set), stamped at write, so one
-- `hasAny` predicate that `user_bloom` serves finds them. `session_namespace` is the
-- namespace the request named as its own, which holds its session: a session erasure
-- deletes the rows of that namespace's session, whatever namespace each read. The sort key
-- does not order rows by namespace, session or person, so each erasure step's filter has a
-- bloom index.
-- `expires_at` is stamped from `run_reads_retention_days` at write, at most a year ahead.
--
-- This file's number is also the label-write gate (label_scope.LABEL_MIGRATION): reads are
-- recorded once every live process runs it, and bots.create sets the two bot columns below
-- only then.
CREATE TABLE IF NOT EXISTS loom.run_reads
(
    `org` LowCardinality(String),
    `run_key` String,
    `kind` LowCardinality(String),
    `namespace` String,
    `incarnation` UInt64 DEFAULT 0,
    `audience` String DEFAULT '',
    `principal_set` String DEFAULT '',
    `family` String DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `session_namespace` String DEFAULT '',
    `actor` String DEFAULT '',
    `subjects` Array(String) DEFAULT [],
    `first_read_at` DateTime64(3) DEFAULT now64(3),
    `expires_at` DateTime,
    INDEX ns_bloom namespace TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX session_bloom session_id TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX user_bloom subjects TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(first_read_at)
ORDER BY (org, run_key, kind, namespace, incarnation, audience)
TTL expires_at
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- A bot's companion writer (the bot whose writes may continue its runs) and whether it
-- declares what each write was derived from (server/auth/bot_flags.py). Both default to
-- "no flag", which is what a row a build that does not know them writes.
ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS `companion_writer` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `declares_derivation` UInt8 DEFAULT 0;

-- The namespaces the handler of a call whose answer is stored noted it served from
-- (server/core/idempotency.py), which a replay of a content call records as the resend's
-- run's reads, as the first call recorded them. Empty: a handler that noted none, and a
-- row a build that does not know the column wrote. Namespace names, no content.
ALTER TABLE loom.idempotency
    ADD COLUMN IF NOT EXISTS `served_namespaces` Array(String);
