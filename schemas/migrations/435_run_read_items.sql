-- Per-item reads (docs/architecture/labels.md, "Per-item reads and attribution"): a read
-- that serves a mirrored document records it in loom.run_reads as kind 'item', one row per
-- run key it is held under and one under the reader's writer identity ('wid:<identity>'),
-- with `namespace` the document's mirror and `item` its source URI. `reader_person` is the
-- person the read was made as ('' for a bot read under an audience), `delegator` the
-- person a delegated or acting-for read was made for. A read whose items could not be
-- recorded leaves kind 'item_incomplete' under each of those keys. Every record stays a
-- row of its own: two items of one mirror are two rows, and a read takes the newest
-- `first_read_at` of an entry. The document erasure step finds an item's rows through
-- `item_bloom`; `subjects` holds `reader_person` and `delegator` too, so a user erasure
-- finds them.
--
-- A bot can be declared to keep contexts apart (`isolates_contexts`, server/auth/bot_flags.py):
-- its writes are then attributed to its reads made under the same delegating person and
-- audience alone. The default reads as "no flag".
--
-- This file's number is the per-item gate (label_scope.PER_ITEM_MIGRATION): items are
-- recorded once every live process runs it, and bots.create sets the flag only then.
ALTER TABLE loom.run_reads
    ADD COLUMN IF NOT EXISTS `item` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `reader_person` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `delegator` String DEFAULT '',
    ADD INDEX IF NOT EXISTS item_bloom item TYPE bloom_filter(0.01) GRANULARITY 4;

ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS `isolates_contexts` UInt8 DEFAULT 0;

-- Each mirrored document a call whose answer is stored served, by its mirror and source URI,
-- so a replay of the answer records it as the first call did (run_reads.record_replay).
-- Empty: a call that served none, and a row a build that does not know the column wrote.
ALTER TABLE loom.idempotency
    ADD COLUMN IF NOT EXISTS `served_items` Array(Tuple(String, String));
