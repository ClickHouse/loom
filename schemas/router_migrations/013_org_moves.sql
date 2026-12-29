-- An org's moves between cells (docs/architecture/cells.md, "Moving an org"). `loom cell
-- move` opens a move here with the operator credential, and every later step of it is a
-- compare-and-set on its row's state and owner.

-- One row per move. `state` runs open -> flipping -> flipped -> done, or open -> aborted
-- (and `reversed` for a move a reverse move took over). `owner` is the id of the run that
-- may act on it now; `owners` keeps, by id, each owner's kind and process; `unwaited` the
-- owners a takeover has replaced but not yet outlasted.
CREATE TABLE IF NOT EXISTS loom_router.moves (
    move_id text COLLATE "C" PRIMARY KEY CHECK (move_id ~ '^[0-9a-f]{32}$'),
    org text COLLATE "C" NOT NULL REFERENCES loom_router.placements (org),
    from_cell text COLLATE "C" NOT NULL REFERENCES loom_router.cells (cell),
    to_cell text COLLATE "C" NOT NULL REFERENCES loom_router.cells (cell),
    state text NOT NULL
        CHECK (state IN ('open', 'flipping', 'flipped', 'done', 'aborted', 'reversed')),
    owner text COLLATE "C" NOT NULL CHECK (owner ~ '^[0-9a-f]{32}$'),
    owners jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(owners) = 'object'),
    unwaited text[] NOT NULL DEFAULT '{}',
    opened_at timestamptz NOT NULL DEFAULT now(),
    state_at timestamptz NOT NULL DEFAULT now(),
    CHECK (from_cell <> to_cell)
);
-- At most one unfinished move of an org.
CREATE UNIQUE INDEX IF NOT EXISTS moves_one_unfinished ON loom_router.moves (org)
    WHERE state IN ('open', 'flipping', 'flipped');
CREATE INDEX IF NOT EXISTS moves_by_org ON loom_router.moves (org, opened_at);

-- Both cells of every unfinished move, from its open until it ends: one move per cell.
CREATE TABLE IF NOT EXISTS loom_router.move_cells (
    cell text COLLATE "C" PRIMARY KEY REFERENCES loom_router.cells (cell),
    move_id text COLLATE "C" NOT NULL REFERENCES loom_router.moves (move_id)
);

-- Each placement a move changed, appended at its flip and never changed.
CREATE TABLE IF NOT EXISTS loom_router.placement_moves (
    move_id text COLLATE "C" PRIMARY KEY REFERENCES loom_router.moves (move_id),
    org text COLLATE "C" NOT NULL,
    from_cell text COLLATE "C" NOT NULL,
    to_cell text COLLATE "C" NOT NULL,
    flipped_at timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION loom_router.placement_moves_append_only() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'a placement move is appended once and never changed or deleted';
END;
$$;
DROP TRIGGER IF EXISTS placement_moves_append_only ON loom_router.placement_moves;
CREATE TRIGGER placement_moves_append_only BEFORE UPDATE OR DELETE
    ON loom_router.placement_moves
    FOR EACH ROW EXECUTE FUNCTION loom_router.placement_moves_append_only();
DROP TRIGGER IF EXISTS placement_moves_no_truncate ON loom_router.placement_moves;
CREATE TRIGGER placement_moves_no_truncate BEFORE TRUNCATE ON loom_router.placement_moves
    FOR EACH STATEMENT EXECUTE FUNCTION loom_router.placement_moves_append_only();

-- A placement changes its cell only at its move's flip: an UPDATE of `cell` alone passes
-- while a `flipping` move of the org names OLD.cell -> NEW.cell and the transaction carries
-- that move's owner (`loom_router.move_owner`, set local). Every other UPDATE, a DELETE and
-- a TRUNCATE stay refused.
CREATE OR REPLACE FUNCTION loom_router.placements_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.org = OLD.org AND NEW.placed_at = OLD.placed_at
        AND NEW.cell <> OLD.cell AND EXISTS (
            SELECT 1 FROM loom_router.moves m
            WHERE m.org = OLD.org AND m.state = 'flipping'
                AND m.from_cell = OLD.cell AND m.to_cell = NEW.cell
                AND m.owner = current_setting('loom_router.move_owner', true)
        )
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'a placement changes only at its move''s flip and is never deleted';
END;
$$;
