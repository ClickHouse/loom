-- The last holder of the delivery that let go of it with none of its inserts out, when no
-- holder before it could have one out either (`pg_memory.hold_back`, `hand_over`). The next
-- claim then replaces no sender: its completion deletes the row, where a takeover's keeps
-- it settled for the insert bound. An older build leaves the column as it is, so what it
-- lets go of reads as a takeover.
ALTER TABLE loom.memory_deliveries
    ADD COLUMN IF NOT EXISTS quiet_token bigint NOT NULL DEFAULT 0;
