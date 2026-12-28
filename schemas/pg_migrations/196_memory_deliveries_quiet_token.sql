-- The last claim of the delivery that handed it back with none of its inserts out, when no
-- claim before it could have one out either (`pg_memory.hold_back`). The next claim then
-- replaces no sender: its completion deletes the row, where a takeover's keeps it settled
-- for the insert bound. An older build leaves it as it is, and its claims read as takeovers.
ALTER TABLE loom.memory_deliveries
    ADD COLUMN IF NOT EXISTS quiet_token bigint NOT NULL DEFAULT 0;
