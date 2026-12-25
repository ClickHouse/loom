-- A Stop asked on any replica; the replica that leases the running turn polls for it.
ALTER TABLE chat_turns ADD COLUMN IF NOT EXISTS stop_requested_at timestamptz;
-- Ended turns whose platform signals are not cleared yet: the settle sweep's pick.
CREATE INDEX IF NOT EXISTS chat_turns_unsettled ON chat_turns (updated_at)
    WHERE state IN ('posted', 'failed', 'dead') AND marks->'open' <> '{}'::jsonb;
