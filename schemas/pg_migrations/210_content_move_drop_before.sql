-- loom.content_moves.drop_before: for a split, the source's clock under every lease at its
-- flip, before which every original its drop deletes was inserted; NULL for a whole move
-- (docs/architecture/content-shards.md#moving-a-namespace). A time only: no memory or
-- document content.
ALTER TABLE loom.content_moves ADD COLUMN IF NOT EXISTS drop_before timestamptz;
