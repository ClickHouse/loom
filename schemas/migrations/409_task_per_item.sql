-- A task outcome or run board line written after a per-item read follows the outcome of
-- that write (docs/architecture/labels.md, "Tasks and the run board"). `item_set_id` is
-- the line's interned item set in loom.label_item_sets (0: no item), `kept_person` the
-- one identity that reads its text ('' when the line is labelled or carries no item): a
-- person for a kept line, a bot's or token's writer identity for a withheld one. Other
-- readers see a fixed placeholder for a kept line, and a reader whose check refuses an
-- item of a labelled line is not served, listed or counted the row. A task event carries
-- the line of the note or outcome it records.
--
-- This file's number is the task line gate (label_scope.LINE_PER_ITEM_MIGRATION): a build
-- that predates it would serve a kept line's text, so no line carries an item until
-- every live process runs it.
ALTER TABLE loom.tasks
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `kept_person` String DEFAULT '';

ALTER TABLE loom.task_events
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `kept_person` String DEFAULT '';

ALTER TABLE loom.run_state
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `kept_person` String DEFAULT '';
