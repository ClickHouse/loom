-- A cell's org record (docs/architecture/cells.md, "The org registry"). Every process of a
-- cell holds the live rows of loom.orgs in memory and refuses an org whose state is not
-- `active`; once loom.org_registry_state.required_at is set it also refuses an org with no
-- row that it holds or would place. This build never writes loom.orgs. A writer must take
-- each change_seq from one sequence under one lock held to commit, so a reader that has
-- seen seq N has seen every commit below N. The sequence, the lock and the columns the
-- writer needs land with it.

CREATE TABLE IF NOT EXISTS loom.orgs (
    org text COLLATE "C" PRIMARY KEY,
    -- No CHECK: a state a later build adds reads as unknown here, and the gate refuses it.
    state text NOT NULL,
    change_seq bigint NOT NULL
);

-- The delta every refresh reads (change_seq > cursor); nextval keeps it unique.
CREATE INDEX IF NOT EXISTS orgs_by_change_seq ON loom.orgs (change_seq);
-- The start-up load reads live rows only, never walking tombstones.
CREATE INDEX IF NOT EXISTS orgs_live ON loom.orgs (org) WHERE state <> 'deleted';

-- One row per cell database once the registry is required; required_at is never cleared.
CREATE TABLE IF NOT EXISTS loom.org_registry_state (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    required_at timestamptz NOT NULL
);

-- Each process's last acknowledged cell-state read, on this Postgres's clock, and the org
-- change_seq it has applied: the acknowledgement a fence waits on. A process writes its
-- row before its first read, at change_seq 0.
CREATE TABLE IF NOT EXISTS loom.cell_readers (
    participant text COLLATE "C" PRIMARY KEY,
    read_at timestamptz NOT NULL,
    orgs_seq bigint NOT NULL
);
