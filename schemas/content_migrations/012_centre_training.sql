-- A slice's centres and its training mark as a training writes them
-- (docs/architecture/content-shards.md#training).
-- `vector_centres.parent`: a fine centre's coarse list.
-- `vector_centres.rows`: the rows a centre's list held when it was computed, and on a
-- generation's complete row the rows that generation was trained on.
-- `pass_marks.nonce`: a training mark's lease nonce, so a mark whose lease expired, was
-- released, taken over or handed over reads as a stopped training.
ALTER TABLE vector_centres ADD COLUMN IF NOT EXISTS `parent` UInt32 DEFAULT 0;
ALTER TABLE vector_centres ADD COLUMN IF NOT EXISTS `rows` UInt64 DEFAULT 0;
ALTER TABLE pass_marks ADD COLUMN IF NOT EXISTS `nonce` UUID DEFAULT toUUID('00000000-0000-0000-0000-000000000000');
