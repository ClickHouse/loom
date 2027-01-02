-- A hold wait's erasure scope, named as `loom.erasure_hold_waits` names it, which says what
-- the release leg runs on its document once no hold names it
-- (docs/architecture/content-shards.md#erasure): a user erasure's step (`user_id`, the
-- scope of every wait written before this file), and for a namespace's, a list's or a
-- label reach's the end of the versions `versions` names. Ids only, as the rest of the row.
ALTER TABLE hold_waits ADD COLUMN IF NOT EXISTS `scope_type` LowCardinality(String) DEFAULT 'user_id';
ALTER TABLE hold_waits ADD COLUMN IF NOT EXISTS `versions` Array(UInt64) DEFAULT [];
