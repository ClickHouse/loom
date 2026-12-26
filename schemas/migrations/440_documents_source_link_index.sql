-- A bloom filter skip index on loom.documents' `source_link`, for knowledge.source.locate,
-- which finds the documents whose stored link is a given link within one namespace
-- (docs/architecture/document-sources.md, Check a link).
--
-- Metadata only: inserts and merges write the index into every new part. A part written
-- before this file is read whole by that statement until a merge rewrites it; no
-- MATERIALIZE INDEX runs at boot.
ALTER TABLE loom.documents
    ADD INDEX IF NOT EXISTS source_link_bloom source_link TYPE bloom_filter(0.01) GRANULARITY 4;
