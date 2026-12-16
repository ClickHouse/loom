-- Under the Postgres authority, the active keyed records
-- (server/memory/store/pg_records.py): one head per (org, namespace, schema_name,
-- memory_key), the record ClickHouse keeps active in loom.memory_records, with its field
-- rows in loom.record_fields. A record written with no key (memory_key '') has no head:
-- nothing supersedes, folds or locks it, so it lives in the ClickHouse projection alone.
-- A superseded or retired version is no row here: the commit that closes a record
-- deletes its head, its field rows with it, and puts the closed version in its
-- `record.publish` job, so history stays in ClickHouse (loom.memory_records,
-- loom.memory_record_versions). `record_json` is the sorted JSON string a record write
-- builds, not jsonb, and a field's `value_string` holds json.dumps of its text, which
-- Postgres stores for any string. Rows are inserted and deleted, never updated in place.
CREATE TABLE IF NOT EXISTS loom.records (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    schema_name text COLLATE "C" NOT NULL,
    memory_key text COLLATE "C" NOT NULL CHECK (memory_key <> ''),
    record_id uuid NOT NULL,
    schema_id uuid NOT NULL,
    memory_id uuid,
    identity_agent text COLLATE "C" NOT NULL DEFAULT '',
    user_id text COLLATE "C" NOT NULL DEFAULT '-',
    session_id text COLLATE "C" NOT NULL DEFAULT '-',
    record_json text NOT NULL DEFAULT '{}',
    valid_at timestamptz,
    valid_to timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    version bigint NOT NULL,
    -- One active record a key.
    PRIMARY KEY (org, namespace, schema_name, memory_key),
    -- A read by id, and the key the field rows reference.
    CONSTRAINT records_id UNIQUE (org, namespace, record_id)
);
-- A user erasure's heads, read in pages in key order, and its residue count.
CREATE INDEX IF NOT EXISTS records_by_user
    ON loom.records (org, user_id, namespace, schema_name, memory_key);
-- The namespaces holding a decision key, read across the org's namespaces.
CREATE INDEX IF NOT EXISTS records_decision_keys
    ON loom.records (org, memory_key, namespace) WHERE schema_name = 'decision';

-- A head's field rows: one per field name, deleted with their head.
CREATE TABLE IF NOT EXISTS loom.record_fields (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    record_id uuid NOT NULL,
    field_name text COLLATE "C" NOT NULL,
    field_type text COLLATE "C" NOT NULL,
    value_string text NOT NULL DEFAULT '""',
    -- NaN and the infinities, as ClickHouse's Float64 holds them.
    value_number double precision NOT NULL DEFAULT 0,
    value_bool boolean NOT NULL DEFAULT false,
    value_state text COLLATE "C" NOT NULL DEFAULT 'value',
    evidence_id uuid,
    PRIMARY KEY (org, namespace, record_id, field_name),
    FOREIGN KEY (org, namespace, record_id)
        REFERENCES loom.records (org, namespace, record_id) ON DELETE CASCADE
);
