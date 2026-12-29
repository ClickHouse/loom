-- loom.content_restores: one row per restore of a content shard (org '') or of one org of
-- a pooled shard, written by `loom content restore` (docs/architecture/content-shards.md
-- #restore): its last finished step, so a run that stops resumes from it, the backup it
-- restores and when that backup started, the shard a whole-shard restore registered for
-- the restored database, and when the run ended, before which no backup of the shard it
-- restored is restored again. At most one unfinished run a (shard, org). Ids, steps and
-- times only: no memory or document content.
CREATE TABLE IF NOT EXISTS loom.content_restores (
    org text COLLATE "C" NOT NULL,
    run_id uuid NOT NULL,
    shard bigint NOT NULL CHECK (shard > 0),
    step text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    backup text NOT NULL,
    backup_started_at timestamptz NOT NULL,
    target bigint NOT NULL DEFAULT 0,
    ended_at timestamptz,
    PRIMARY KEY (org, run_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS content_restores_open
    ON loom.content_restores (org, shard) WHERE step <> 'done';

-- A content shard a whole-shard restore replaced is `replaced`: no namespace is placed on
-- it, and no pass, backup or check reaches it again.
ALTER TABLE loom.content_shards DROP CONSTRAINT IF EXISTS content_shards_state_check;
ALTER TABLE loom.content_shards ADD CONSTRAINT content_shards_state_check
    CHECK (state IN ('active', 'closed', 'replaced'));
