-- The Postgres half of schemas/migrations/427_label_item_sets.sql under the Postgres memory
-- authority, where the label sets live (docs/architecture/labels.md, "Per-item entries"):
-- the interned item sets, keyed as their ClickHouse twin is sorted, so a repeated insert of
-- a set stores nothing new and loses no item, and the two label set columns that name one.
-- The item index serves the read of the sets that hold an item. Text columns sort as
-- ClickHouse compares bytes (COLLATE "C"); `item_set_id` holds the unsigned ClickHouse id
-- as the bigint of the same 64 bits.
CREATE TABLE IF NOT EXISTS loom.label_item_sets (
    org text COLLATE "C" NOT NULL,
    item_set_id bigint NOT NULL,
    mirror text COLLATE "C" NOT NULL,
    source_uri text COLLATE "C" NOT NULL,
    first_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, item_set_id, mirror, source_uri)
);
CREATE INDEX IF NOT EXISTS label_item_sets_by_item
    ON loom.label_item_sets (org, mirror, source_uri);

ALTER TABLE loom.label_sets
    ADD COLUMN IF NOT EXISTS item_set_id bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS item_count integer NOT NULL DEFAULT 0;
