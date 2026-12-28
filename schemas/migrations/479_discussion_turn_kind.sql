-- What each turn of a map is: '' for a message (a comment, a chat message, a spoken turn) or
-- `event` for a tracker's field change (an issue's status, resolution or assignee changed),
-- aligned with `turn_speaker`. A map with no event turn holds [], as does a row a build
-- without the column wrote, and a reader serves '' for every turn of a row whose array does
-- not match its turns. A turn kind, no content and no identifier: the table's erasure steps
-- cover it with the row. The sort key and the engine are unchanged. The build that runs it is
-- the first that writes an issue's event turns (`ISSUE_EVENTS_MIGRATION`).
ALTER TABLE loom.discussion_turns
    ADD COLUMN IF NOT EXISTS `turn_kind` Array(LowCardinality(String)) DEFAULT []
    AFTER `turn_author_kind`;
