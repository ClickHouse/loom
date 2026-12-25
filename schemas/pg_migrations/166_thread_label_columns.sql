-- The Postgres half of schemas/migrations/420_derived_label_columns.sql for the thread
-- heads under the Postgres authority: a thread's title is derived from its turns, so the
-- head carries their removals (docs/architecture/labels.md, "Derived rows"). Neither
-- column is indexed, so a title write stays a HOT update. `label_set_id` holds the
-- unsigned ClickHouse id as the bigint of the same 64 bits.
ALTER TABLE loom.conversation_threads
    ADD COLUMN IF NOT EXISTS label_set_id bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS reach_removed text[] COLLATE "C" NOT NULL DEFAULT '{}';
