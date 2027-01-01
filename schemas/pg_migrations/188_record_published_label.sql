-- The label columns a record head's version was published with, under the Postgres
-- memory authority (server/memory/store/pg_records.py; docs/architecture/labels.md,
-- "Every rewrite carries them"): the object a `record.publish` payload entry carries
-- beside the record's rows, {} for the defaults. A write or a retirement that closes the
-- head publishes the closed version with it, so the close reaches the readers its
-- version reached and no others. NULL on a head a build before this file wrote, whose
-- close takes its writer's memory row's label instead. No read judges a head by it.
ALTER TABLE loom.records ADD COLUMN IF NOT EXISTS published_label jsonb;
