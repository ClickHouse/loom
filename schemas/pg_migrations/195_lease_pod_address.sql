-- A content writer's lease row names where its holder takes forwarded writes and handover
-- requests: its pod address on the writer listener (docs/architecture/content-writers.md).
-- Written at a take and at a handover, cleared at a release; null for every other lease.
ALTER TABLE loom.leases ADD COLUMN IF NOT EXISTS pod_address text;
