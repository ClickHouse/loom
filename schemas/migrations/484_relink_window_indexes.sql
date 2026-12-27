-- Minmax indexes on the times a graph relink sweep after a build's first reads from:
-- `updated_at` in loom.memory (`graph_relink.written_keys`) and `seen_at` in the two
-- key-link tables (`graph_relink.unlinked_page`). Each passes over the granules of a
-- namespace that hold no row written, or key link seen, since the sweep before began.
-- Metadata only: inserts and merges write the index into every new part, and a part
-- written before this file has none; no MATERIALIZE INDEX runs at boot.
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS updated_at_minmax updated_at TYPE minmax GRANULARITY 1;
ALTER TABLE loom.entity_triple_memories
    ADD INDEX IF NOT EXISTS seen_at_minmax seen_at TYPE minmax GRANULARITY 1;
ALTER TABLE loom.entity_edge_memories
    ADD INDEX IF NOT EXISTS seen_at_minmax seen_at TYPE minmax GRANULARITY 1;
