-- Under the Postgres authority, the record of the legal holds
-- (server/knowledge/store/pg_legal_holds.py): one row per (org, namespace, hold_no), the
-- hold's newest ClickHouse row under the same column names. Every hold write inserts its
-- row into ClickHouse loom.legal_holds and then upserts it here, the newer version
-- winning, and `loom reconcile` reads the record whole, by key, to bring the store that
-- was restored up to the other. Every hold read stays on ClickHouse. `reason`,
-- `placed_by`, `updated_by`, `released_by` and `targets` (the list of
-- [kind, value, source_id]) hold JSON text (json.dumps), which Postgres stores for any
-- string, so no hold write is refused for its text. The first boot under the Postgres
-- authority records the holds ClickHouse holds
-- (server/knowledge/app/legal_holds_boot.py). A namespace's erasure scrubs a released
-- hold's row with its ClickHouse row, and an org's deletion deletes the org's rows.
CREATE TABLE IF NOT EXISTS loom.legal_holds (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    hold_no integer NOT NULL,
    agent text COLLATE "C" NOT NULL DEFAULT '-',
    user_id text COLLATE "C" NOT NULL DEFAULT '-',
    session_id text COLLATE "C" NOT NULL DEFAULT '-',
    state text COLLATE "C" NOT NULL,
    reason text NOT NULL DEFAULT '""',
    targets text NOT NULL DEFAULT '[]',
    placed_by text NOT NULL DEFAULT '""',
    placed_at timestamptz(3) NOT NULL,
    updated_by text NOT NULL DEFAULT '""',
    updated_at timestamptz(3) NOT NULL,
    released_by text NOT NULL DEFAULT '""',
    released_at timestamptz(3),
    erased_at timestamptz(3),
    version bigint NOT NULL CHECK (version >= 0),
    PRIMARY KEY (org, namespace, hold_no)
);
