-- A commit makes a memory's content key in Postgres alone, with pgcrypto's
-- `gen_random_bytes`, so no process supplies or keeps key bytes
-- (docs/architecture/storage-authority.md, "Content keys"). pgcrypto is a trusted
-- extension: the role that owns the database creates it.
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- The last rewrite of each key partition (`content_keys_<part>`): `started_at` is when the
-- rewrite began (NULL before the first), recorded once it finished. An erasure that deleted
-- keys asks for a rewrite after its delete committed, and one that began later serves it, so
-- erasures waiting on one partition share a rewrite. `deletes` counts the transactions that
-- deleted keys in the partition, each adding one, and `covered` is the count the last
-- finished rewrite read before its copy began: a decision purge call rewrites only while
-- `deletes` is above it. No content.
CREATE TABLE IF NOT EXISTS loom.content_key_rewrites (
    part integer PRIMARY KEY CHECK (part >= 0 AND part < 64),
    started_at timestamptz,
    deletes bigint NOT NULL DEFAULT 0,
    covered bigint NOT NULL DEFAULT 0
);

-- Set once a boot has sealed every memory row stored plain and rewritten the tables
-- that held them; no boot seals after that. No content.
CREATE TABLE IF NOT EXISTS loom.content_seal (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    done_at timestamptz NOT NULL
);

-- Set in the transaction of an erasure page that deleted a content key: the saga's
-- `content_keys.rewrite` rewrites the org's key partition only when its scope did.
ALTER TABLE loom.erasure_ledger ADD COLUMN IF NOT EXISTS keys_deleted boolean NOT NULL DEFAULT false;
