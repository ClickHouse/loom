-- Each content key is stored wrapped under its org's wrap key (docs/architecture/
-- storage-authority.md, "Content keys"), so an erasure's keys are made unreadable by
-- retiring the wrap they sit under, not by rewriting their key partition: the org's live
-- keys are re-wrapped under a new wrap at a paced rate, the old wrap is deleted, and only
-- the small table of wraps is rewritten. The answer keys' table is rewritten the same way.
--
-- One row an org that has had keys, deleted only by the org's deletion: whether its keys
-- owe a retirement (`owed_since`), the retirement in progress (`retiring`, the generation
-- it retires, the walk's cursors, and the partition's file and size its heap walk covers),
-- the count of wrap deletes that retirement's deleted wrap took (`wrap_deleted_seq`), and
-- the newest generation every wrap up to which is deleted and rewritten out of its table's
-- file (`cleared_through`). No content.
CREATE TABLE IF NOT EXISTS loom.content_key_retirements (
    org text COLLATE "C" PRIMARY KEY,
    owed_since timestamptz,
    claimed_at timestamptz,
    stepped_at timestamptz,
    retiring integer,
    cursor_block bigint,
    end_block bigint,
    walk_file text,
    cursor_namespace text COLLATE "C",
    cursor_key_id uuid,
    wrap_deleted_seq bigint,
    cleared_through integer NOT NULL DEFAULT 0
);
-- The retirement worker's two picks read only the orgs owed a retirement and those with one
-- in progress, not one row for every org.
CREATE INDEX IF NOT EXISTS content_key_retirements_due ON loom.content_key_retirements
    (owed_since, org) WHERE owed_since IS NOT NULL AND retiring IS NULL;
CREATE INDEX IF NOT EXISTS content_key_retirements_next ON loom.content_key_retirements
    (stepped_at, org) WHERE retiring IS NOT NULL;

-- `loom.content_key_wraps`: an org's wrap keys by generation, one row an org and two during
-- a retirement. No content: a key is random, made by `gen_random_bytes`. An org's deletion
-- deletes its wraps in the statement that deletes its retirement row: an org with no
-- retirement row has no wrap, so its first key insert can make generation 1.
CREATE TABLE IF NOT EXISTS loom.content_key_wraps (
    org text COLLATE "C" NOT NULL
        REFERENCES loom.content_key_retirements (org) ON DELETE CASCADE,
    generation integer NOT NULL,
    key bytea NOT NULL CHECK (octet_length(key) = 32),
    PRIMARY KEY (org, generation)
);
-- ANALYZE would copy up to 101 keys into pg_statistic, where they outlive their rows.
ALTER TABLE loom.content_key_wraps ALTER COLUMN key SET STATISTICS 0;

-- The table as migration 044 made it, holding plain keys, is copied, then dropped with
-- every key and dead key version in its files. Its name, its partitions' and their indexes'
-- make way for the new layout's.
ALTER TABLE loom.content_keys RENAME TO content_keys_old;
ALTER INDEX loom.content_keys_pkey RENAME TO content_keys_old_pkey;
DO $$
BEGIN
    FOR i IN 0..63 LOOP
        EXECUTE format('ALTER TABLE loom.%I RENAME TO %I', 'content_keys_' || i,
                       'content_keys_old_' || i);
        EXECUTE format('ALTER INDEX loom.%I RENAME TO %I', 'content_keys_' || i || '_pkey',
                       'content_keys_old_' || i || '_pkey');
    END LOOP;
END
$$;

-- `key` is the content key encrypted under the org's wrap of generation `wrap` (AES-256,
-- CBC with no padding: a random key wrapped deterministically; the AES-GCM tag of the
-- content sealed under it gives integrity). Fillfactor 50 keeps a retirement's re-wrap of a
-- heap page's rows on that page (HOT); the vacuum cost settings hold the vacuum after it to
-- a rate of its own, and a freeze age of 0 freezes a re-wrapped page in the visit that
-- already writes it.
CREATE TABLE loom.content_keys (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    key_id uuid NOT NULL,
    wrap integer NOT NULL,
    key bytea NOT NULL CHECK (octet_length(key) = 32),
    PRIMARY KEY (org, namespace, key_id)
) PARTITION BY HASH (org);

DO $$
BEGIN
    FOR i IN 0..63 LOOP
        EXECUTE format(
            'CREATE TABLE loom.%I PARTITION OF loom.content_keys '
            'FOR VALUES WITH (MODULUS 64, REMAINDER %s) '
            'WITH (fillfactor = 50, autovacuum_vacuum_cost_delay = 20, '
            'autovacuum_vacuum_cost_limit = 200, autovacuum_freeze_min_age = 0)',
            'content_keys_' || i, i
        );
    END LOOP;
END
$$;
-- Set on the parent once its partitions exist, which sets every one.
ALTER TABLE loom.content_keys ALTER COLUMN key SET STATISTICS 0;

-- Keyed by the table a rewrite owes: `loom.content_key_wraps`, `loom.answer_keys` or
-- `pg_catalog.pg_statistic`. The key partitions' rows go with the plain keys. `owed_since`:
-- when its oldest delete not yet rewritten out was counted, null when none is owed.
DELETE FROM loom.content_key_rewrites WHERE relation <> 'loom.answer_keys';
ALTER TABLE loom.content_key_rewrites ADD COLUMN IF NOT EXISTS owed_since timestamptz;
UPDATE loom.content_key_rewrites SET owed_since = now() WHERE deletes > covered;

-- Where ANALYZE ran on a plain key column, or on the log or copy table a killed pg_repack
-- run left of a key partition or of `loom.answer_keys` (dropped below), `pg_statistic`
-- holds keys it copied, in the rows this migration deletes and in the dead rows of earlier
-- runs: the catalog owes a rewrite. A column ANALYZE never ran on has no row, live or dead.
INSERT INTO loom.content_key_rewrites (relation, deletes, owed_since)
SELECT 'pg_catalog.pg_statistic', 1, now()
WHERE EXISTS (
    SELECT 1 FROM pg_stats
    WHERE (schemaname = 'loom' AND attname = 'key'
           AND (tablename ~ '^content_keys_old(_[0-9]+)?$' OR tablename = 'answer_keys'))
       OR (schemaname = 'repack' AND tablename IN (
               SELECT kind || c.oid FROM pg_class c
               JOIN pg_namespace n ON n.oid = c.relnamespace,
               unnest(ARRAY['log_', 'table_']) AS kind
               WHERE n.nspname = 'loom' AND c.relkind = 'r'
                 AND (c.relname ~ '^content_keys_old_[0-9]+$' OR c.relname = 'answer_keys')))
);

-- An answer key's statistics too; the type change, to the same type, removes those ANALYZE
-- already collected without rewriting the table.
ALTER TABLE loom.answer_keys ALTER COLUMN key SET STATISTICS 0, ALTER COLUMN key TYPE bytea;

-- A retirement row and generation 1 an org with keys, then its keys wrapped under it.
INSERT INTO loom.content_key_retirements (org) SELECT DISTINCT org FROM loom.content_keys_old;
INSERT INTO loom.content_key_wraps (org, generation, key)
SELECT org, 1, gen_random_bytes(32) FROM loom.content_key_retirements;
INSERT INTO loom.content_keys (org, namespace, key_id, wrap, key)
SELECT k.org, k.namespace, k.key_id, 1, encrypt(k.key, w.key, 'aes-cbc/pad:none')
FROM loom.content_keys_old k
JOIN loom.content_key_wraps w ON w.org = k.org AND w.generation = 1;

-- What a pg_repack run killed on an old partition or on `loom.answer_keys` left: its
-- trigger, its log and copy tables (the copy holds keys) and its type, the tables before
-- the type a log's column has. Each is found in the catalog first, which needs no privilege
-- on the `repack` schema: a role without it has nothing to drop there unless a run left
-- something. The extension stays, which an administrator created.
DO $$
DECLARE
    left_over record;
BEGIN
    FOR left_over IN
        WITH repacked AS (
            SELECT c.oid::text AS id FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'loom' AND c.relkind = 'r'
              AND (c.relname ~ '^content_keys_old_[0-9]+$' OR c.relname = 'answer_keys')
        )
        SELECT 'TABLE' AS kind, c.relname AS name
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN repacked p ON c.relname IN ('log_' || p.id, 'table_' || p.id)
        WHERE n.nspname = 'repack' AND c.relkind = 'r'
        UNION ALL
        SELECT 'TYPE', t.typname
        FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        JOIN repacked p ON t.typname = 'pk_' || p.id
        WHERE n.nspname = 'repack'
        ORDER BY 1
    LOOP
        EXECUTE format('DROP %s repack.%I', left_over.kind, left_over.name);
    END LOOP;
END
$$;
DROP TRIGGER IF EXISTS repack_trigger ON loom.answer_keys;
DROP TABLE IF EXISTS loom.content_keys_old;

-- An erasure's receipt: the newest wrap generation its key deletes read (null: it deleted
-- no content key), and the count of answer key deletes its fence took (null: it deleted no
-- answer key).
ALTER TABLE loom.erasure_ledger DROP COLUMN IF EXISTS keys_deleted;
ALTER TABLE loom.erasure_ledger ADD COLUMN IF NOT EXISTS key_generation integer;
ALTER TABLE loom.erasure_ledger ADD COLUMN IF NOT EXISTS answer_key_seq bigint;
-- An erasure in flight here may have deleted answer keys under an earlier build, which
-- recorded that delete on no ledger row: it waits for the answer keys' rewrite owed now.
UPDATE loom.erasure_ledger l SET answer_key_seq = a.deletes
FROM loom.content_key_rewrites a
WHERE a.relation = 'loom.answer_keys' AND a.deletes > a.covered
  AND l.completed_at IS NULL AND l.abandoned_at IS NULL;
