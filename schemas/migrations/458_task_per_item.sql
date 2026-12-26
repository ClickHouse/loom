-- A task outcome or run line written after a per-item read follows the outcome of that
-- write (docs/architecture/labels.md, "Tasks and the run board"). `item_set_id` is the
-- line's interned item set in loom.label_item_sets (0: no item), `kept_person` the one
-- identity that reads its text ('' when the line is labelled or carries no item): a
-- person for a kept line, a bot's or token's writer identity for a withheld one. Other
-- readers see a fixed placeholder for a kept line, and a reader whose check refuses an
-- item of a labelled line is not served, listed or counted the row, or reads its text
-- as ''. A task event carries the line of the note or outcome it records, a run row the
-- line of its final response and summary, a run intent the line of its summary, a run
-- check the line of its command and summary.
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

-- Beside the texts the line covers, so `version` stays the last column.
ALTER TABLE loom.run_state
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0 AFTER `last_action`,
    ADD COLUMN IF NOT EXISTS `kept_person` String DEFAULT '' AFTER `item_set_id`;

ALTER TABLE loom.agent_runs
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `kept_person` String DEFAULT '';

-- Beside `summary`, and merged as it is: a key's rows keep the line of the summary kept.
ALTER TABLE loom.run_intents
    ADD COLUMN IF NOT EXISTS `item_set_id` SimpleAggregateFunction(anyLast, UInt64) DEFAULT 0
        AFTER `summary`,
    ADD COLUMN IF NOT EXISTS `kept_person` SimpleAggregateFunction(anyLast, String) DEFAULT ''
        AFTER `item_set_id`;

-- Beside the texts the line covers.
ALTER TABLE loom.run_checks
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0 AFTER `summary`,
    ADD COLUMN IF NOT EXISTS `kept_person` String DEFAULT '' AFTER `item_set_id`;
