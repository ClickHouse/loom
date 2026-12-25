-- The Postgres half of schemas/migrations/409_task_per_item.sql under the Postgres memory
-- authority: a task row's line. The outbox row holds the whole event as JSON, so an
-- event's line reaches loom.task_events with no column here. `task.counts` keeps summing
-- loom.task_counts, whose triggers count every row, and subtracts per group the labelled
-- rows a caller's check refuses; tasks_per_item serves that correction and the left-out
-- read of a list or pull, which select only rows whose line carries an item.
ALTER TABLE loom.tasks
    ADD COLUMN IF NOT EXISTS item_set_id bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS kept_person text NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS tasks_per_item ON loom.tasks (org, inbox, namespace, status)
    WHERE item_set_id <> 0;
