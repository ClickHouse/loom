-- Whether the call whose answer is stored wrote, removed or was served a row that not
-- every reader of its namespace reads (server/core/idempotency.py,
-- request_work.touched_labelled): a replay of the answer runs no handler, so its ledger row
-- reads this to keep no payload, as the first call's row kept none. 0: a call that touched
-- no such row, and a row a build that does not know the column wrote. No content.
ALTER TABLE loom.idempotency
    ADD COLUMN IF NOT EXISTS `touched_labelled` UInt8 DEFAULT 0;
