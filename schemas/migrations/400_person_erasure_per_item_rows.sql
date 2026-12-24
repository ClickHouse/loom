-- A person (speaker) erasure's per-item rows: the derived rows stored in a mirror or
-- whose label carries a per-item entry, each shown only to a requester whom every item's
-- list admits (docs/architecture/speaker-erasure.md, "Per-item rows"). A confirmation
-- records such a row it leaves outside its reach with `per_item` = 1, so a later
-- confirmation still judges it, and a later preview lists and counts only rows with 0:
-- the table keeps no item, so it cannot check a reader against the row's lists. The
-- column joins no sort key and the table has no projection, so the ALTER changes
-- metadata only.
--
-- This file is also the build's schema version past the first build whose person
-- erasure tells per-item rows apart (PERSON_PER_ITEM_MIGRATION in
-- server/erasure/domain/per_item_rows.py). A confirmation whose preview record holds a
-- per-item row is accepted only once every live process runs this version
-- (machines.fleet_at): an older build would count the row in the receipt's derived
-- figures and record it outside its reach for every admin to list.
ALTER TABLE loom.speaker_outside_rows
    ADD COLUMN IF NOT EXISTS `per_item` UInt8 DEFAULT 0;
