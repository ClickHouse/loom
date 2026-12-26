-- The Postgres half of schemas/migrations/458_task_per_item.sql under the Postgres memory
-- authority: a task row's line. The outbox row holds the whole event as JSON, so an
-- event's line reaches loom.task_events with no column here. `task.counts` keeps summing
-- loom.task_counts, whose triggers count every row, and subtracts per group the labelled
-- rows a caller's check refuses; 178_tasks_per_item.sql builds the index that correction
-- and a pull's read of the labelled todo lines take.
ALTER TABLE loom.tasks
    ADD COLUMN IF NOT EXISTS item_set_id bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS kept_person text NOT NULL DEFAULT '';
