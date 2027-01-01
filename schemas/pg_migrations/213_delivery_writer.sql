-- The writer who committed the revision a delivery publishes, and that a delivery's marker
-- names: the commit's writer (`kind:subject`, its audit row's), whom a copy's journal row
-- does not hold, as a tombstone or a pin keeps its earlier writer's `actor`; '' where no
-- writer is known (a direct write's marker, or a row an older build wrote). A read that
-- serves a derived shadow it does not list waits there for its caller's own revisions
-- alone, found by this column (docs/architecture/labels.md#waiting-for-publication). An
-- id, never a value; a user erasure rewrites it.
ALTER TABLE loom.memory_deliveries ADD COLUMN IF NOT EXISTS actor text COLLATE "C" NOT NULL DEFAULT '';
ALTER TABLE loom.memory_unconfirmed ADD COLUMN IF NOT EXISTS actor text COLLATE "C" NOT NULL DEFAULT '';
