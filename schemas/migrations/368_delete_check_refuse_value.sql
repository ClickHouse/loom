-- Whether the delete of a memory.delete_version check refuses the text it removes: 1 for a
-- delete, 0 for a withdrawal (`withdraw_version`), which records no refusal. The tombstone
-- a check's recovery writes again reads the choice here (server/memory/app/handlers.py).
-- A row written without the column reads 1: a check with no choice is finished as a
-- refusing delete. memory.delete_version takes a withdrawal only once every live process
-- runs this version (`WITHDRAWAL_MIGRATION` in server/memory/store/delete_checks.py,
-- `machines.require_fleet_cached`): an older build does not read the column, so its
-- recovery of a withdrawal's check would record a refusal, which nothing lifts.
ALTER TABLE loom.delete_version_checks
    ADD COLUMN IF NOT EXISTS refuse_value UInt8 DEFAULT 1;
