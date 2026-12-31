-- The writer of the revision a delivery publishes, and of the revision a delivery's marker
-- names: the journal row's `actor` (`kind:subject`), '' where no writer is known (a direct
-- write's marker, or a row an older build wrote). A read that serves a derived shadow it
-- does not list waits there for its caller's own revisions alone, found by this column
-- (docs/architecture/labels.md#waiting-for-publication). An id, never a value.
ALTER TABLE loom.memory_deliveries ADD COLUMN IF NOT EXISTS actor text COLLATE "C" NOT NULL DEFAULT '';
ALTER TABLE loom.memory_unconfirmed ADD COLUMN IF NOT EXISTS actor text COLLATE "C" NOT NULL DEFAULT '';
