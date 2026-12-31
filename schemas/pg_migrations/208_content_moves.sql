-- loom.content_moves: one row per move of a content namespace to another shard, written by
-- `loom content move` (docs/architecture/content-shards.md#moving-a-namespace): the shard
-- entries it moves from and the shard it moves to, its last finished step, so a run that
-- stops resumes from it, its insert-time watermarks, how long a copy it sent to the target
-- may still be running, when it flipped and when it ended. At most one unfinished move a
-- namespace. Ids, steps and times only: no memory or document content.
CREATE TABLE IF NOT EXISTS loom.content_moves (
    org text COLLATE "C" NOT NULL,
    move_id uuid NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    ns_id bigint NOT NULL,
    source jsonb NOT NULL,
    target bigint NOT NULL CHECK (target > 0),
    step text NOT NULL,
    t0 timestamptz,
    t1 timestamptz,
    sending_until timestamptz,
    started_at timestamptz NOT NULL DEFAULT now(),
    flipped_at timestamptz,
    ended_at timestamptz,
    PRIMARY KEY (org, move_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS content_moves_open
    ON loom.content_moves (org, namespace) WHERE ended_at IS NULL;
