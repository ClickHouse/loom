-- Where each chunk's window sits in its document's text
-- (docs/architecture/content-shards.md#segments), in characters, `window_end` exclusive.
-- A segment runs from its window's start, or from 0 for chunk 0, to the next chunk's
-- window start, and the window may reach into the segments after it. Plain, so a read
-- picks the segments a window reaches into without opening any.
ALTER TABLE segments ADD COLUMN IF NOT EXISTS `window_start` UInt32;
ALTER TABLE segments ADD COLUMN IF NOT EXISTS `window_end` UInt32;
