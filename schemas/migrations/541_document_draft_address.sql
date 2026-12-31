-- loom.document_drafts gains what its author's write decided about the draft's address,
-- which the draft's publish decides over in its place (`writes._publish_under_claim`):
-- the person who publishes it did not write it, and their label scope is not the
-- author's. `unserved_version` is the version of the deleted row its author's write left
-- at the address under the draft's name when the row there was one its author is not
-- served, 0 for none: the publish decides over a deleted row there no newer than that one
-- as over none (an erasure of a later writer can leave an older version the newest), and
-- over a newer row as stored. `beside_version` is the version of the live document under
-- the other name of the address, one its author is not served, that the author's write
-- would have removed with its row, 0 for none: the publish removes it while that version
-- is still the live one. A row an older build wrote, or wrote again, keeps 0 in both: its
-- publish decides over the address as stored. No sort key changes and the table has no
-- projection: the ALTER changes metadata only.
ALTER TABLE loom.document_drafts
    ADD COLUMN IF NOT EXISTS `unserved_version` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `beside_version` UInt64 DEFAULT 0;
