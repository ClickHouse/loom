-- A mark episode's label, as the cell's `loom.document_marks` holds it: the label set and
-- removals of the document version the episode describes, and `withheld`, which keeps a
-- version from every reader while its label still names that version. A read of a derived
-- shadow's open marks serves a row only where the reader's label condition admits its
-- episode, as main's does (docs/architecture/content-shards.md#the-tables). A target's
-- episode carries 0, [] and 0; an episode stored without them carries label 0, which no
-- label set is, so no reader of a shadow is served it. None is content or an identifier.
ALTER TABLE document_marks ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0;
ALTER TABLE document_marks ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE document_marks ADD COLUMN IF NOT EXISTS `withheld` UInt8 DEFAULT 0;
