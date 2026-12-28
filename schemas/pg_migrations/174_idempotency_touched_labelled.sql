-- Whether the call whose answer is stored wrote, removed or was served a row that not
-- every reader of its namespace reads, as the ClickHouse column of the same name holds it.
-- Null reads as false: a call that touched no such row, a claim that has no answer yet,
-- and a row a build that does not know the column stored. No content. No default: adding
-- it rewrites no row.
ALTER TABLE loom.idempotency ADD COLUMN IF NOT EXISTS touched_labelled boolean;
