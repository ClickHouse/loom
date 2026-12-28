-- A cell's directory state gains `retired`: a cell emptied of its orgs and taken out of
-- service (docs/architecture/cells.md, "Moving an org"). Its hosts and issuers leave the
-- routing table, `loom cell each` skips it and attach refuses its name. This build writes
-- no `retired` row; it only reads one.
ALTER TABLE loom_router.cells DROP CONSTRAINT IF EXISTS cells_state_check;
ALTER TABLE loom_router.cells ADD CONSTRAINT cells_state_check
    CHECK (state IN ('attaching', 'serving', 'retired'));
