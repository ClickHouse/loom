-- The keys an org's replay answers (`loom.idempotency.response_body`) are sealed under
-- (docs/architecture/storage-authority.md, "Content keys"): one per org and UTC day of the
-- answers' claims, made by Postgres when a store finds none. The expiry sweep deletes a
-- day's key once every answer of that day has expired. The erasure that removes the org's
-- answers deletes its keys and rewrites this table, so the next store makes another. Keyed
-- by the org of the claims, as `loom.idempotency` is. No content.
CREATE TABLE IF NOT EXISTS loom.answer_keys (
    org text COLLATE "C" NOT NULL,
    day date NOT NULL,
    key bytea NOT NULL CHECK (octet_length(key) = 32),
    PRIMARY KEY (org, day)
);

-- The expiry sweep's delete of past days.
CREATE INDEX IF NOT EXISTS answer_keys_by_day ON loom.answer_keys (day);

-- `loom.content_key_rewrites` counts the deletes of `loom.answer_keys` too, so each row is
-- keyed by the name of the table of keys it counts: `loom.content_keys_<part>` for a key
-- partition, until now keyed by `part`, or `loom.answer_keys`. No release reads `part`.
ALTER TABLE loom.content_key_rewrites ADD COLUMN IF NOT EXISTS relation text COLLATE "C";
UPDATE loom.content_key_rewrites SET relation = 'loom.content_keys_' || part;
ALTER TABLE loom.content_key_rewrites DROP CONSTRAINT IF EXISTS content_key_rewrites_pkey;
ALTER TABLE loom.content_key_rewrites ADD CONSTRAINT content_key_rewrites_pkey
    PRIMARY KEY (relation);
ALTER TABLE loom.content_key_rewrites DROP COLUMN part;
