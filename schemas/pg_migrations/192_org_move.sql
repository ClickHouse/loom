-- The readers of an org move between cells (docs/architecture/cells.md, "Moving an org").
-- This build writes no state but `held`: every column and table below is read, and none is
-- written but by a later build's `loom cell move`.

-- A cell's tenancy row gains the move's state. `held` serves the org; `draining`, `moving`
-- and `sealed` are the source's steps, `incoming` the target's until the flip, and `moved`
-- a cell that no longer holds the org (`peer_cell`, `peer_host` say where). A write of
-- `state` takes a seq from loom.orgs_change_seq under the registry's writer lock
-- (server/core/org_registry.py), so the cell-state read applies it in one order with
-- loom.orgs.
ALTER TABLE loom.tenancy
    ADD COLUMN IF NOT EXISTS state text NOT NULL DEFAULT 'held'
        CHECK (state IN ('held', 'draining', 'moving', 'sealed', 'moved', 'incoming')),
    ADD COLUMN IF NOT EXISTS move_id text COLLATE "C",
    ADD COLUMN IF NOT EXISTS owner text COLLATE "C",
    ADD COLUMN IF NOT EXISTS peer_cell text COLLATE "C",
    ADD COLUMN IF NOT EXISTS peer_host text,
    ADD COLUMN IF NOT EXISTS pass_started bigint,
    ADD COLUMN IF NOT EXISTS pass_done bigint,
    ADD COLUMN IF NOT EXISTS source_residue boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS state_at timestamptz,
    ADD COLUMN IF NOT EXISTS change_seq bigint NOT NULL DEFAULT 0;

-- Each reader row carries the fence window of the process that wrote it, its own
-- `org_registry.fence_window()` plus `ch.write_limit_s()`, and its refresh bound,
-- `org_registry.skip_window()`, the longest it goes between two writes of the row while it
-- keeps reading; so a move judges a row by the settings of its writer, not the mover's.
-- NULL: written by an earlier build.
ALTER TABLE loom.cell_readers
    ADD COLUMN IF NOT EXISTS window_s double precision,
    ADD COLUMN IF NOT EXISTS refresh_s double precision;

-- The rows written for an org in `draining` or `moving`, by table and primary key, which
-- the move copies again (`tenancy_fence` marks them).
CREATE TABLE IF NOT EXISTS loom.cell_move_dirty (
    move_id text COLLATE "C" NOT NULL,
    tbl text COLLATE "C" NOT NULL,
    pk jsonb NOT NULL,
    marks bigint NOT NULL DEFAULT 1,
    PRIMARY KEY (move_id, tbl, pk)
);

-- The marks a pass took from loom.cell_move_dirty, held until its copy commits.
CREATE TABLE IF NOT EXISTS loom.cell_move_claimed (
    move_id text COLLATE "C" NOT NULL,
    pass bigint NOT NULL,
    tbl text COLLATE "C" NOT NULL,
    pk jsonb NOT NULL,
    PRIMARY KEY (move_id, tbl, pk)
);

-- The bucket objects a move copied, by unit.
CREATE TABLE IF NOT EXISTS loom.cell_move_objects (
    move_id text COLLATE "C" NOT NULL,
    unit text COLLATE "C" NOT NULL,
    key text COLLATE "C" NOT NULL,
    PRIMARY KEY (move_id, unit, key)
);

-- Each copied unit's record at the target: a Postgres range's lower key bound or a
-- ClickHouse unit's `<k>/<bucket>` in `unit` ('' for an unsplit unit), with its fingerprint
-- and parts as the authority mover records them. `org` leads the key as on every org table;
-- every statement names the move too.
CREATE TABLE IF NOT EXISTS loom.cell_move_units (
    org text COLLATE "C" NOT NULL,
    move_id text COLLATE "C" NOT NULL,
    source_table text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    partition_id text COLLATE "C" NOT NULL DEFAULT '',
    unit text COLLATE "C" NOT NULL DEFAULT '',
    fingerprint text NOT NULL,
    parts text NOT NULL DEFAULT '',
    verified_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, move_id, source_table, namespace, partition_id, unit)
);

-- The function behind `tenancy_fence`, which a move puts on its cell's org tables and
-- idempotency tables for its length (server/core/cell_triggers.py, `create_statement`),
-- with no WHEN, so it judges every session, and no arguments, so it has one definition on
-- every table. It reads the row's org's tenancy row by key and decides by its state:
--
--   no row, `held`   everything passes;
--   `draining`       everything but an INSERT into knowledge_jobs;
--   `moving`         a delivery's bookkeeping and the narrowing writes listed below;
--   `sealed`, `moved`, `incoming`
--                    only the move's own session (`loom.move_id` and `loom.move_owner`
--                    equal to the row's), and any DELETE of memory_unconfirmed or
--                    memory_vector_stage rows, which a lane's sweep runs for many orgs;
--                    at a `moved` row whose move has ended here (no `move_id`), also a
--                    DELETE of governance_outbox rows, which the cell keeps and whose day
--                    delete takes that org's rows as any org's.
--
-- A row it passes in `draining` or `moving` is marked in loom.cell_move_dirty under its
-- partitioned parent's name, by the primary-key columns the catalog names (the whole row
-- for a table with none). A session that sets `loom.move_id` passes only while this cell's
-- row of that move names its owner. A refusal raises SQLSTATE LT002 with the row's org,
-- state and peer as JSON in its DETAIL.
CREATE OR REPLACE FUNCTION loom.tenancy_fence() RETURNS trigger
    LANGUAGE plpgsql
    VOLATILE
    SECURITY INVOKER
    SET search_path = pg_catalog, loom, pg_temp
AS $$
DECLARE
    row_org text;
    row_state text;
    row_move text;
    row_owner text;
    row_peer_cell text;
    row_peer_host text;
    -- A custom setting reset after a SET reads '', which counts as unset.
    session_move text := coalesce(current_setting('loom.move_id', true), '');
    session_owner text := coalesce(current_setting('loom.move_owner', true), '');
    own boolean;
    base_table text;
    key_columns text[];
    old_row jsonb;
    new_row jsonb;
    passes boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        row_org := OLD.org;
    ELSE
        row_org := NEW.org;
    END IF;
    IF row_org IS NULL OR row_org IN ('', '-', '*') THEN
        RETURN NULL;
    END IF;
    SELECT t.state, t.move_id, t.owner, t.peer_cell, t.peer_host
        INTO row_state, row_move, row_owner, row_peer_cell, row_peer_host
        FROM loom.tenancy t WHERE t.org = row_org COLLATE "C";
    -- No row, or a row with no move, is not the session's own (never NULL).
    own := coalesce(session_move <> '' AND row_move = session_move
                    AND row_owner = session_owner, false);
    IF session_move <> '' AND NOT own AND NOT EXISTS (
        SELECT 1 FROM loom.tenancy t
        WHERE t.move_id = session_move COLLATE "C" AND t.owner = session_owner COLLATE "C"
    ) THEN
        RAISE EXCEPTION 'move % is not owned by this session', session_move
            USING ERRCODE = 'LT002', TABLE = TG_TABLE_NAME, SCHEMA = TG_TABLE_SCHEMA,
                  DETAIL = json_build_object('org', row_org, 'state', 'superseded',
                                             'peer_cell', '', 'peer_host', '')::text;
    END IF;
    IF row_state IS NULL OR row_state = 'held' THEN
        RETURN NULL;
    END IF;
    -- A partition's clone fires with TG_RELID naming the partition: judged and marked under
    -- its parent.
    SELECT c.relname INTO base_table FROM pg_class c WHERE c.oid = coalesce(
        (SELECT i.inhparent FROM pg_inherits i WHERE i.inhrelid = TG_RELID), TG_RELID);
    IF TG_OP <> 'INSERT' THEN
        old_row := to_jsonb(OLD);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        new_row := to_jsonb(NEW);
    END IF;
    IF row_state = 'draining' THEN
        passes := NOT (TG_OP = 'INSERT' AND base_table = 'knowledge_jobs');
    ELSIF row_state = 'moving' THEN
        passes := CASE base_table
            -- A delivery's clear, claim, lease bump and attempt count.
            WHEN 'memory_deliveries' THEN TG_OP IN ('UPDATE', 'DELETE')
            WHEN 'knowledge_deliveries' THEN TG_OP IN ('UPDATE', 'DELETE')
            WHEN 'audit_outbox' THEN TG_OP IN ('UPDATE', 'DELETE')
            WHEN 'summary_deliveries' THEN TG_OP IN ('UPDATE', 'DELETE')
            WHEN 'content_deliveries' THEN TG_OP IN ('UPDATE', 'DELETE')
            WHEN 'task_outbox' THEN TG_OP IN ('UPDATE', 'DELETE')
            WHEN 'memory_unconfirmed' THEN TG_OP IN ('INSERT', 'DELETE')
            WHEN 'memory_vector_stage' THEN TG_OP = 'DELETE'
            -- A late clear stamps the journal row it points at, and nothing else.
            WHEN 'memory_journal' THEN TG_OP = 'UPDATE'
                AND old_row - 'delivered_at' = new_row - 'delivered_at'
            -- The narrowing writes: each only takes access away.
            WHEN 'service_accounts' THEN TG_OP = 'UPDATE'
                AND old_row ->> 'revoked_at' IS NULL AND new_row ->> 'revoked_at' IS NOT NULL
                AND old_row - '{revoked_at,revoked_by}'::text[]
                    = new_row - '{revoked_at,revoked_by}'::text[]
            WHEN 'org_scim_tokens' THEN TG_OP = 'UPDATE'
                AND old_row ->> 'revoked_at' IS NULL AND new_row ->> 'revoked_at' IS NOT NULL
                AND old_row - 'revoked_at' = new_row - 'revoked_at'
            WHEN 'machine_identities' THEN TG_OP = 'UPDATE'
                AND NOT (new_row ->> 'active')::boolean
                AND old_row - '{active,updated_by,updated_at}'::text[]
                    = new_row - '{active,updated_by,updated_at}'::text[]
            WHEN 'org_model_calls' THEN TG_OP <> 'DELETE'
                AND NOT (new_row ->> 'enabled')::boolean
                AND (TG_OP = 'INSERT' OR NOT (old_row ->> 'locked')::boolean
                     OR (new_row ->> 'locked')::boolean)
            WHEN 'namespace_grants' THEN TG_OP <> 'DELETE'
                AND new_row ->> 'revoked_at' IS NOT NULL
            WHEN 'principal_groups' THEN TG_OP = 'UPDATE'
                AND old_row - '{updated_at,version,deleted}'::text[]
                    = new_row - '{updated_at,version,deleted}'::text[]
                AND ((new_row ->> 'deleted')::boolean OR NOT (old_row ->> 'deleted')::boolean)
            WHEN 'principal_group_members' THEN TG_OP = 'DELETE'
            WHEN 'sso_links' THEN TG_OP <> 'DELETE' AND NOT (new_row ->> 'linked')::boolean
            WHEN 'cache_generations' THEN
                (TG_OP = 'INSERT' AND (new_row ->> 'generation')::bigint = 1)
                OR (TG_OP = 'UPDATE' AND old_row - 'generation' = new_row - 'generation'
                    AND (new_row ->> 'generation')::bigint > (old_row ->> 'generation')::bigint)
            WHEN 'scope_generations' THEN TG_OP <> 'DELETE' AND new_row ->> 'scope' = '*' AND (
                (TG_OP = 'INSERT' AND (new_row ->> 'generation')::bigint = 1)
                OR (TG_OP = 'UPDATE' AND old_row - 'generation' = new_row - 'generation'
                    AND (new_row ->> 'generation')::bigint > (old_row ->> 'generation')::bigint))
            WHEN 'governance_outbox' THEN TG_OP = 'INSERT'
                AND new_row ->> 'effect' = 'restrictive'
            ELSE false
        END;
    ELSE
        IF own OR (TG_OP = 'DELETE' AND base_table IN ('memory_unconfirmed', 'memory_vector_stage'))
            OR (TG_OP = 'DELETE' AND base_table = 'governance_outbox' AND row_state = 'moved'
                AND row_move IS NULL)
        THEN
            RETURN NULL;
        END IF;
        passes := false;
    END IF;
    IF NOT coalesce(passes, false) THEN
        RAISE EXCEPTION 'org % is moving between cells (%)', row_org, row_state
            USING ERRCODE = 'LT002', TABLE = TG_TABLE_NAME, SCHEMA = TG_TABLE_SCHEMA,
                  DETAIL = json_build_object('org', row_org, 'state', row_state,
                                             'peer_cell', coalesce(row_peer_cell, ''),
                                             'peer_host', coalesce(row_peer_host, ''))::text;
    END IF;
    SELECT array_agg(a.attname::text ORDER BY k.n) INTO key_columns
    FROM pg_index i
    CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, n)
    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
    WHERE i.indrelid = TG_RELID AND i.indisprimary;
    -- Both keys when an update changes the key. DO UPDATE takes the mark's row lock, so a
    -- pass that claims it waits for this transaction.
    INSERT INTO loom.cell_move_dirty AS d (move_id, tbl, pk)
    SELECT DISTINCT row_move, base_table, coalesce(
        (SELECT jsonb_object_agg(k, v.r -> k) FROM unnest(key_columns) AS k), v.r)
    FROM (VALUES (old_row), (new_row)) AS v(r)
    WHERE v.r IS NOT NULL
    ON CONFLICT (move_id, tbl, pk) DO UPDATE SET marks = d.marks + 1;
    RETURN NULL;
END;
$$;
