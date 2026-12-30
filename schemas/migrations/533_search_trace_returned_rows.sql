-- The row each returned key came from, one entry per key of `returned_keys` and in its
-- order: the namespace the row is stored in (a labelled row's derived shadow) and the
-- memory's id, the id '' where the hit names no memory row and the namespace '' where
-- the search read none (docs/architecture/labels.md). A read of the log judges a hit
-- that names its row by that row (`key_holders.trace_hits_read`), and serves one that
-- names none only to a reader whose labels hide no row of the namespace. A row logged
-- before this file, or by an older build, holds [] and names no row for any key
-- (docs/architecture/rolling-upgrades.md).
ALTER TABLE loom.search_trace_log
    ADD COLUMN IF NOT EXISTS `returned_rows` Array(Tuple(
        namespace String,
        memory_id String)) DEFAULT [];
