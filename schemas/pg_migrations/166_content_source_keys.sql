-- The keys content shards seal under, under the Postgres authority (docs/architecture/
-- storage-authority.md, "Content shard keys"). Only server/knowledge/store/content_keys.py
-- writes the source keys; the speaker key is made with its org's directory row
-- (server/core/content_directory.py). No memory or document content: random keys, wrapped.

-- `loom.content_source_keys`: the keys of each connector source of a content namespace, and
-- of `source_id` 00000000-0000-0000-0000-000000000000 for its direct writes and uploads.
-- `key_no` counts the keys made at a (namespace, source_id) address: a new key takes one
-- past the address's last row, and a shard head names the number of the key that wrapped
-- its document key. `wrapped` is the key encrypted under the org's wrap of generation
-- `generation` (`loom.content_key_wraps`, as `loom.content_keys.key`). Deleting a key
-- clears both and keeps the row as the address's count, so a key made after an erasure
-- never takes an earlier key's number. The layout is `loom.content_keys`': hash partitions
-- by org, fillfactor 50 so a retirement's re-wrap stays on its page, and no statistics on
-- the key.
CREATE TABLE IF NOT EXISTS loom.content_source_keys (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    source_id uuid NOT NULL,
    key_no smallint NOT NULL CHECK (key_no > 0),
    generation integer,
    wrapped bytea CHECK (octet_length(wrapped) = 32),
    PRIMARY KEY (org, namespace, source_id, key_no),
    CHECK ((generation IS NULL) = (wrapped IS NULL))
) PARTITION BY HASH (org);

DO $$
BEGIN
    FOR i IN 0..63 LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS loom.%I PARTITION OF loom.content_source_keys '
            'FOR VALUES WITH (MODULUS 64, REMAINDER %s) '
            'WITH (fillfactor = 50, autovacuum_vacuum_cost_delay = 20, '
            'autovacuum_vacuum_cost_limit = 200, autovacuum_freeze_min_age = 0)',
            'content_source_keys_' || i, i
        );
    END LOOP;
END
$$;
-- Set on the parent once its partitions exist, which sets every one.
ALTER TABLE loom.content_source_keys ALTER COLUMN wrapped SET STATISTICS 0;

-- The org's speaker key: 32 random bytes wrapped under the org's wrap of generation
-- `speaker_hmac_wrap`, made with the org's row, keying the HMACs a shard's
-- `discussion_turns.speaker_keys` holds.
ALTER TABLE loom.content_orgs
    ADD COLUMN IF NOT EXISTS speaker_hmac_key bytea
        CHECK (octet_length(speaker_hmac_key) = 32),
    ADD COLUMN IF NOT EXISTS speaker_hmac_wrap integer
        CHECK ((speaker_hmac_wrap IS NULL) = (speaker_hmac_key IS NULL));
ALTER TABLE loom.content_orgs ALTER COLUMN speaker_hmac_key SET STATISTICS 0;
