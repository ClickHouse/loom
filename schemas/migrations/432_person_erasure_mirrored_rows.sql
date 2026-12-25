-- A person (speaker) erasure's preview finds the shadow rows whose label set carries one
-- of the person's copies behind a mirror line by the label set alone
-- (`derived_rows.labelled_keys`), and neither table's sort key holds `label_set_id`: these
-- indexes keep that read to the granules holding the label sets asked, not the shadow's
-- whole range. Metadata only: inserts and merges build them into every new part, and a
-- read scans the parts written before this file until a merge rewrites them.
--
-- This file is also the build's schema version past the first build whose person erasure
-- checks a row built from one of the person's copies by that copy's list, in its preview
-- and its export (PERSON_PER_ITEM_MIGRATION in server/erasure/domain/per_item_rows.py). A
-- preview searches the copies only once every live process runs this version
-- (machines.fleet_at): an older build's export would serve such a row to any admin of its
-- namespace. A confirmation whose preview record holds a per-item row waits for it too.
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS label_set_bloom label_set_id TYPE bloom_filter(0.01) GRANULARITY 4;
ALTER TABLE loom.memory_versions
    ADD INDEX IF NOT EXISTS label_set_bloom label_set_id TYPE bloom_filter(0.01) GRANULARITY 4;
