-- The plain columns a segment read uses (docs/architecture/content-shards.md#segments).
-- Where each chunk's window sits in its document's text, in characters, `window_end`
-- exclusive. A segment runs from its window's start, or from 0 for chunk 0, to the next
-- chunk's window start, and the window may reach into the segments after it. Plain, so a
-- read picks the segments a window reaches into without opening any.
ALTER TABLE segments ADD COLUMN IF NOT EXISTS `window_start` UInt32;
ALTER TABLE segments ADD COLUMN IF NOT EXISTS `window_end` UInt32;
-- How many chunks the segment's version has, so a read knows when it holds every one.
ALTER TABLE segments ADD COLUMN IF NOT EXISTS `chunk_count` UInt32;
