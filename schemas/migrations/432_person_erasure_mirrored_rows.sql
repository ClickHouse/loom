-- A person (speaker) erasure's preview finds the shadow rows whose label set carries one
-- of the person's copies behind a mirror line by the label set alone
-- (`derived_rows.labelled_keys`), and neither table's sort key holds `label_set_id`: these
-- indexes keep that read to the granules holding the label sets asked, not the whole
-- sort-key range of the shadows asked. Metadata only: inserts and merges build them into
-- new parts, and the read takes a part written before this file over that range.
--
-- Both tables are partitioned by month and an old month's parts rarely merge again, so
-- they may never gain the index. No MATERIALIZE INDEX builds it for them: that is a
-- mutation over every part of both tables, and the read it would speed is bounded by the
-- shadows' (org, namespace) range and runs at most once per preview block. A shadow of
-- 2,000,000 heads and 6,000,000 versions reads in 144 ms over that range, 93 ms with the
-- index.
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
