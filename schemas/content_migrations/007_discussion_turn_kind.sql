-- What each turn of a map is, as the cell's `loom.discussion_turns` holds it: '' for a
-- message or `event` for a tracker's field change, aligned with the map's turns. A map with
-- no event turn holds [], and a reader serves '' for every turn of a row whose array does
-- not match its turns. A turn kind is no content and no identifier, so it is held plain,
-- as `turn_author_kind` is.
ALTER TABLE discussion_turns ADD COLUMN IF NOT EXISTS `turn_kind` Array(LowCardinality(String)) DEFAULT [];
