-- The class the statement of a proposal declared (`derived`, `external` or `imported`): an
-- accept writes the proposed record as the decision's version with the strictest of that
-- class, the row's and the live record's, as a version the same statement writes directly
-- is stored. '' is a proposal stored with no class (its statement declared none, or a build
-- without the column stored it), which an accept writes with the row's class and the
-- record's alone, unless the proposal's source is a pull request: its statement is then
-- read as `external`. A state change by a build without the column writes the row with '',
-- and only into a state no accept reads (`superseded`, `accepted`, `declined`). A class
-- name, no content and no identifier: the table's erasure steps cover it with the row.
-- The sort key and the engine are unchanged.
ALTER TABLE loom.decision_proposals
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT ''
    AFTER `record_json`;
