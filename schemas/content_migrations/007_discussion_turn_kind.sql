-- What each turn of a map is, as the cell's `discussion_turns.turn_kind` holds it: '' for a
-- message or `event` for a tracker's field change, aligned with `turn_speaker_ref`, and []
-- for a map with no event turn. A turn kind, no content and no identifier.
ALTER TABLE discussion_turns ADD COLUMN IF NOT EXISTS `turn_kind` Array(LowCardinality(String)) DEFAULT [];
