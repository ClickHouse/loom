-- The stop column and the settle sweep's index, as in the Postgres store. Applied once,
-- by schema_version: SQLite has no ADD COLUMN IF NOT EXISTS.
ALTER TABLE chat_turns ADD COLUMN stop_requested_at TEXT;
CREATE INDEX IF NOT EXISTS chat_turns_unsettled ON chat_turns (next_attempt_at)
    WHERE state IN ('posted', 'failed', 'dead') AND json_extract(marks, '$.open') <> '{}';
