-- The class of the request that wrote a verbatim chunk: what its turns' evidence rows
-- store for a chunk of a conversation, the class of the memory row for a chunk of a long
-- value, and `imported` for a chunk an import wrote. While memory.ask holds unattested
-- `external` rows out of its pool, it holds a chunk of a conversation by this class
-- alone when it is `external`, and reads no evidence row for one that stores a class.
-- '' is a row that stores no class: a chunk of a conversation a build without the column
-- wrote, which the ask reads by the turns its links name, or a chunk of a long value
-- whose memory row stores none, which the ask reads by that row. A class name, no
-- content and no identifier: the table's erasure steps cover it with the row. The sort
-- key and the engine are unchanged.
ALTER TABLE loom.memory_chunks
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
