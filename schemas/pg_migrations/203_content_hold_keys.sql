-- The keys of legal holds on content namespaces, under the Postgres authority
-- (docs/architecture/legal-holds.md#holds-on-content-shards;
-- server/knowledge/store/hold_keys.py). No memory or document content: random keys,
-- wrapped, and the numbers of the keys they keep.

-- `loom.content_hold_keys`: one key per hold, made by the first erasure step that needs it:
-- 32 random bytes wrapped under the org's wrap of generation `generation`
-- (`loom.content_key_wraps`), as `loom.content_source_keys.wrapped`. A retirement of the
-- org's wrap re-wraps it (`content_keys.RETIRED_KEY_TABLES`). The release leg deletes it
-- once the hold is released and the erasure it delayed has run.
CREATE TABLE IF NOT EXISTS loom.content_hold_keys (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    hold_no integer NOT NULL CHECK (hold_no > 0),
    generation integer,
    wrapped bytea CHECK (octet_length(wrapped) = 32),
    PRIMARY KEY (org, namespace, hold_no),
    CHECK ((generation IS NULL) = (wrapped IS NULL))
);
ALTER TABLE loom.content_hold_keys ALTER COLUMN wrapped SET STATISTICS 0;

-- `loom.content_hold_source_keys`: a source key that seals a version the hold
-- (org, namespace, hold_no) keeps, re-wrapped under the hold's key by the transaction that
-- deletes it: the source key `key_no` of `source_id` in the content namespace
-- `key_namespace` (the hold's own namespace, its derived shadow or a mirror of it). One row
-- per (hold, source key), never one per document. A read of a held version whose source key
-- is gone opens it through this row while the hold is active.
CREATE TABLE IF NOT EXISTS loom.content_hold_source_keys (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    hold_no integer NOT NULL,
    key_namespace text COLLATE "C" NOT NULL,
    source_id uuid NOT NULL,
    key_no smallint NOT NULL CHECK (key_no > 0),
    wrapped bytea NOT NULL CHECK (octet_length(wrapped) = 32),
    PRIMARY KEY (org, namespace, hold_no, key_namespace, source_id, key_no)
);
CREATE INDEX IF NOT EXISTS content_hold_source_keys_by_key
    ON loom.content_hold_source_keys (org, key_namespace, source_id, key_no);
ALTER TABLE loom.content_hold_source_keys ALTER COLUMN wrapped SET STATISTICS 0;
