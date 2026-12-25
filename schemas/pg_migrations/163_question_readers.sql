-- The Postgres half of schemas/migrations/410_question_readers.sql under the Postgres
-- memory authority: a task row's readers. The outbox row holds the whole event as JSON, so
-- an event's readers reach loom.task_events with no column here. A row with readers
-- always carries an item set too, so tasks_per_item already holds every row the count
-- correction reads for its readers.
ALTER TABLE loom.tasks
    ADD COLUMN IF NOT EXISTS readers text[] NOT NULL DEFAULT '{}';
