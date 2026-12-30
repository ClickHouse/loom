-- loom.decision_reviews gains `reviewed_version`: the version of the decision row a record
-- was made on (the head decision.review, memory.verify or stewardship.review acted on; a
-- correction's, the version it wrote). A row key of a derived shadow holds the versions
-- of one label set after another, and this table holds no label, so a record of a
-- decision stored there folds only for a reader of the version it names
-- (`decision_reviews.records_of`). 0 on a record an older build wrote, which folds on a
-- decision of the namespace's own name as before and on none stored in a shadow.
ALTER TABLE loom.decision_reviews ADD COLUMN IF NOT EXISTS `reviewed_version` UInt64 DEFAULT 0;
