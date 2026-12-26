-- A minmax index on updated_at in loom.memory.
--
-- A graph relink sweep after a build's first reads the rows of a namespace written since
-- the sweep before began (`graph_relink.written_keys`): the index passes over the
-- granules of the namespace that hold no such row. Metadata only: inserts and merges write
-- the index into every new part, and a part written before this file has none.
--
-- The table is partitioned by month and an old month's parts rarely merge again, so they
-- may never gain the index: both reads of the rows written since (the carried and the
-- declared legs) read such a part's whole range of the namespace in every later sweep. No
-- MATERIALIZE INDEX builds it for them: that is a mutation over every part of the largest
-- table, which a boot would wait on.
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS updated_at_minmax updated_at TYPE minmax GRANULARITY 1;
