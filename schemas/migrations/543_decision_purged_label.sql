-- loom.decision_sources gains `purged_label`: the label of a decision's head as its purge
-- read it before any delete, the name that held the head and the removal entries it
-- carried. The purge records it on the decision's edges and its `deleted` edge keeps it, so
-- in an org that may hold a labelled row the cascade's `deleted` count takes that edge only
-- for a reader whose label condition admits it (docs/architecture/decision-lineage.md#the-cascade).
-- ('', []) means the label is not known: an edge written before this column or by an older
-- build, an earlier incarnation's edge, or one whose decision a move stored under another
-- name. Such an edge counts for no reader there. An older build's insert writes the default,
-- so it never records a label a reader could be admitted by.
ALTER TABLE loom.decision_sources ADD COLUMN IF NOT EXISTS `purged_label` Tuple(namespace String, reach_removed Array(String));
