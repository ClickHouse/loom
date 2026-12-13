-- No schema change. A build from this migration on writes a session saga's
-- `erasure.started` audit row before its `in_progress` ledger row and its
-- `erasure.completed` row before the completed one, failing the step when either is not
-- written; an older build writes both after and passes a failed write. The schema
-- version tells the two apart in loom.instances, which keeps the newest beat of each
-- version for good: `loom restore-carry export` reads from it when a build below this
-- one last ran (`SESSION_RECEIPTS_MIGRATION`).
SELECT 1;
