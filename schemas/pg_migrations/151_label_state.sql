-- The Postgres half of schemas/migrations/350_label_state.sql under the Postgres memory
-- authority (docs/architecture/labels.md): a shadow's label sets and a target's removals,
-- keyed as their ClickHouse twins. Text columns sort as ClickHouse compares bytes
-- (COLLATE "C"). `label_set_id` holds the unsigned ClickHouse id as the bigint of the same
-- 64 bits. Under this authority `memory_current.row` and `knowledge_heads.row` carry the label
-- fields in their jsonb with no column.
CREATE TABLE IF NOT EXISTS loom.label_sets (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    label_set_id bigint NOT NULL,
    input_namespaces text[] COLLATE "C" NOT NULL,
    first_at timestamptz NOT NULL DEFAULT now(),
    actor text COLLATE "C" NOT NULL DEFAULT '',
    removed boolean NOT NULL DEFAULT false,
    PRIMARY KEY (org, namespace, label_set_id)
);

CREATE TABLE IF NOT EXISTS loom.label_removals (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    removed_namespace text COLLATE "C" NOT NULL,
    incarnation bigint NOT NULL,
    rule text COLLATE "C" NOT NULL,
    est_rows bigint NOT NULL DEFAULT 0,
    counted_at timestamptz NOT NULL DEFAULT now(),
    cleared boolean NOT NULL DEFAULT false,
    actor text COLLATE "C" NOT NULL DEFAULT '',
    PRIMARY KEY (org, namespace, removed_namespace, incarnation, rule)
);

-- Working-memory blocks keep real columns under this authority (083_working_memory.sql). No
-- index holds one, so a block write stays a heap-only update.
ALTER TABLE loom.working_memory
    ADD COLUMN IF NOT EXISTS input_namespaces text[] COLLATE "C" NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS label_set_id bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS reach_removed text[] COLLATE "C" NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS derived_from_run text COLLATE "C" NOT NULL DEFAULT '';
