-- The row each returned key came from, one entry per key of `returned_keys` and in its
-- order: the namespace the row is stored in (a labelled row's derived shadow) and the
-- memory's id, each '' where the search read none (docs/architecture/labels.md). A read
-- of the log judges a key by that row (`key_holders.trace_hits_read`). A row logged
-- before this file, or by an older build, holds [], and a reader judges each of its keys
-- by every row the key's name could mean (docs/architecture/rolling-upgrades.md).
ALTER TABLE loom.search_trace_log
    ADD COLUMN IF NOT EXISTS `returned_rows` Array(Tuple(
        namespace String,
        memory_id String)) DEFAULT [];
