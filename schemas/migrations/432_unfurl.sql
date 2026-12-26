-- Unfurled links (docs/features/knowledge.md#unfurling-links-to-allowlisted-hosts).
-- `documents.unfurl_json`: the quoted sections a source's item write appended after the
-- item's text from links to the source's listed hosts, as JSON over the row's own text
-- ({"v":1,"item_sha256","content_sha256","row_sha256","sections":[{"url","fetched_at",
-- "start","end"}],"skipped":{"<outcome>":n}}); '' for none. It lives with the row's text
-- and goes with it.
-- `knowledge_source_controls.unfurl_json`: the source's unfurl option as a namespace admin
-- set it ({"v":1,"hosts":[...],"per_item","timeout_s","max_chars","key_patterns":[...]});
-- '' for off. Admin data, no memory content.
-- Neither is written until every live replica runs this file (`UNFURL_MIGRATION` in
-- server/knowledge/domain/unfurl.py).
ALTER TABLE loom.documents ADD COLUMN IF NOT EXISTS `unfurl_json` String DEFAULT '';
ALTER TABLE loom.knowledge_source_controls ADD COLUMN IF NOT EXISTS `unfurl_json` String DEFAULT '';
