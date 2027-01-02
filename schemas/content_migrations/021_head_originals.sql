-- The originals a version serves, by the hex SHA-256 its `document_blobs` rows key each by:
-- its upload or transcript and its extraction artifact
-- (docs/architecture/content-shards.md#originals). Plain beside the head's sealed metadata,
-- which names them too, as `document_blobs` keys them plain: the masking pass and the
-- erasure steps find an original no live version names without opening a head, and a
-- split copies the originals its buckets' heads name.
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `originals` Array(String) DEFAULT [];
