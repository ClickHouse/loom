-- `loom.memory_revisions` is emptied: no build that runs on this file reads or writes it
-- (docs/architecture/storage-authority.md, "The journal and the vector stage"). First,
-- what the journal and the audit trail still need of its rows is taken from them.

-- The current hour's journal partition, when a copy below is committed into it. The boot
-- adds the hours ahead (`pg_journal.prepare`).
DO $$
DECLARE
    starts timestamptz := date_trunc('hour', now(), 'UTC');
    part text := 'memory_journal_' || to_char(starts AT TIME ZONE 'UTC', 'YYYYMMDDHH24');
BEGIN
    IF to_regclass(format('loom.%I', part)) IS NULL
        AND EXISTS (SELECT 1 FROM loom.memory_deliveries WHERE committed_at IS NULL) THEN
        EXECUTE format(
            'CREATE TABLE loom.%I (LIKE loom.memory_journal INCLUDING DEFAULTS) '
            'WITH (autovacuum_vacuum_insert_threshold = -1)', part);
        EXECUTE format(
            'ALTER TABLE loom.memory_journal ATTACH PARTITION loom.%I '
            'FOR VALUES FROM (%L) TO (%L)', part, starts, starts + interval '1 hour');
    END IF;
END $$;

-- Each delivery an older build wrote (`committed_at` NULL) points at a journal copy of its
-- revision, committed now. A revision whose payload was cleared copies its key's head when
-- the head is that revision; one cleared and since superseded has nothing to send, so its
-- delivery points at no row and a claim parks it (`pg_memory.PAYLOAD_CLEARED`).
INSERT INTO loom.memory_journal (org, namespace, seq, committed_at, user_id, agent,
    session_id, memory_key, memory_id, version, content_sha256, actor, source_class,
    request_id, payload)
SELECT r.org, r.namespace, r.seq, now(), r.user_id,
       coalesce(r.agent, r.row->>'agent', c.agent, ''),
       coalesce(r.session_id, r.row->>'session_id', c.session_id, ''),
       coalesce(r.memory_key, r.row->>'memory_key', c.memory_key, ''),
       r.memory_id, r.version, r.content_sha256, r.actor, r.source_class, r.request_id,
       -- The row as a head stores it: without the fields its typed columns hold, with its
       -- tags.
       jsonb_build_object('row', (coalesce(r.row, c.row) - ARRAY['org', 'namespace',
           'agent', 'user_id', 'session_id', 'memory_key', 'memory_id', 'version',
           'content_sha256']) || jsonb_build_object('tags',
           coalesce(coalesce(r.row, c.row)->'tags', '[]'::jsonb)), 'audit', r.audit)
FROM loom.memory_deliveries d
JOIN loom.memory_revisions r USING (org, namespace, seq)
LEFT JOIN loom.memory_current c ON c.org = r.org AND c.memory_id = r.memory_id
    AND c.namespace = r.namespace AND c.seq = r.seq
WHERE d.committed_at IS NULL AND coalesce(r.row, c.row) IS NOT NULL;

UPDATE loom.memory_deliveries SET committed_at = now() WHERE committed_at IS NULL;

-- A delivery that points at no journal row and still owes ClickHouse its revision's audit
-- row hands it to the outbox, which publishes it: the audit trail outlives the revision. A
-- delivery left owing nothing is settled, its lease ending now, and the retention worker
-- deletes it (`pg_memory.sweep_settled`).
INSERT INTO loom.audit_outbox (org, namespace, row_hash, audit, due_at)
SELECT r.org, r.namespace, r.audit->>'row_hash', r.audit, now()
FROM loom.memory_deliveries d
JOIN loom.memory_revisions r USING (org, namespace, seq)
WHERE d.targets & 4 <> 0 AND NOT EXISTS (
    SELECT 1 FROM loom.memory_journal j
    WHERE (j.org, j.namespace, j.seq, j.committed_at)
        = (d.org, d.namespace, d.seq, d.committed_at))
ON CONFLICT DO NOTHING;

UPDATE loom.memory_deliveries d SET targets = d.targets & ~4,
    lease_until = CASE WHEN d.targets & ~4 = 0 THEN now() ELSE d.lease_until END
FROM loom.memory_revisions r
WHERE (r.org, r.namespace, r.seq) = (d.org, d.namespace, d.seq) AND d.targets & 4 <> 0
    AND NOT EXISTS (
        SELECT 1 FROM loom.memory_journal j
        WHERE (j.org, j.namespace, j.seq, j.committed_at)
            = (d.org, d.namespace, d.seq, d.committed_at));

-- Each namespace's floor covers the revisions emptied below, which the journal lacks: the
-- history reads serve them from ClickHouse, and `loom reconcile`, which cannot count one
-- of them written after an erasure, refuses that erasure (`steps_pg.pg_written_after`).
INSERT INTO loom.memory_journal_floor AS f
    (org, namespace, through_seq, through_committed_at)
SELECT org, namespace, max(seq), max(committed_at) FROM loom.memory_revisions
GROUP BY org, namespace
ON CONFLICT (org, namespace) DO UPDATE
SET through_seq = GREATEST(f.through_seq, EXCLUDED.through_seq),
    through_committed_at =
        GREATEST(f.through_committed_at, EXCLUDED.through_committed_at);

TRUNCATE loom.memory_revisions;
