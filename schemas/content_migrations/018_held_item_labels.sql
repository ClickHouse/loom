-- A held row's label, as the cell's `loom.knowledge_held_items` holds it: the label set
-- and removals of the document version the row describes, and `label_carried` 1 on a row
-- that carries them. A write's screen reads a person's decision on a held value only from
-- a row its writer's label scope admits; a row stored without them is read as one an
-- older build wrote. Neither is content or an identifier, so both are held plain.
ALTER TABLE knowledge_held_items ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0;
ALTER TABLE knowledge_held_items ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE knowledge_held_items ADD COLUMN IF NOT EXISTS `label_carried` UInt8 DEFAULT 0;
