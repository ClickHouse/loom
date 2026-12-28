-- A bitmap row as a writer's batch inserts it (docs/architecture/content-shards.md#bitmaps):
-- its access-group indexes as plain values in `indexes`, which is not stored, and which
-- `groups` folds into its bitmap state, since a client sends no aggregate state.
ALTER TABLE access_principal_groups ADD COLUMN IF NOT EXISTS `indexes` Array(UInt32) EPHEMERAL;
ALTER TABLE access_principal_groups MODIFY COLUMN `groups` AggregateFunction(groupBitmap, UInt32) DEFAULT arrayReduce('groupBitmapState', indexes);
