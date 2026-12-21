-- When a knowledge head was first committed: since when its address has had a head in
-- its namespace. No statement writes the column. Every insert of a head names its
-- columns, so a new head takes the default, the time of its insert, and no commit
-- changes it, a write over a deleted document's head included; a head an erasure
-- removed and a later write inserts again takes a new time. The default is stable, so
-- the column is added without a rewrite of the table, and a head stored before it reads
-- the time of this statement. The replay of a namespace erasure after a ClickHouse
-- restore reads it: docs/architecture/legal-holds.md ("Erasures and legal holds").
ALTER TABLE loom.knowledge_heads
    ADD COLUMN IF NOT EXISTS first_committed_at timestamptz NOT NULL DEFAULT now();
