-- The changes the next drain of a permission feed asks for in a page, 0 for
-- knowledge_source_feed_changes_per_page (docs/architecture/document-sources.md
-- #permission-feeds): a drain whose first page's own list reads did not fit its time halves
-- it, and one that applies a page with none cut doubles it back. A count: no memory or
-- document content.
ALTER TABLE loom.permission_feeds ADD COLUMN IF NOT EXISTS page_size integer NOT NULL DEFAULT 0;
