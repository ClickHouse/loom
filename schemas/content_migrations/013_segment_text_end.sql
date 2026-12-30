-- Where each segment's text ends in its document's text, in characters, exclusive: the next
-- chunk's window start, or the text's length for the last segment
-- (docs/architecture/content-shards.md#segments). Plain, so a grep sizes a version's text
-- without opening it. The last window's end can fall short of the text's length: text no
-- window holds, such as a heading line, sits in the segment before it.
ALTER TABLE segments ADD COLUMN IF NOT EXISTS `text_end` UInt32;
