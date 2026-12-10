-- An 'unmarked' hint row beside every literal longer than 8 tokens (the protocol constant
-- refusals.ANCHOR) that has no 'anchored' mark: builds before the mark recorded long
-- literals without one, and an import can copy such a row. The table's Postgres writers
-- add the hint for what they insert (`server.memory.store.refusals.hint_unmarked`), so a
-- check can read the long lengths a scope holds without a mark from these rows alone.
-- A hint carries the literal's key and digest with kind 'unmarked' and refuses nothing.
INSERT INTO loom.memory_refusals (org, namespace, agent, user_id, session_id, scope_kind,
    scope_value, actor, source_class, kind, units, digest, created_at)
SELECT l.org, l.namespace, l.agent, l.user_id, l.session_id, l.scope_kind, l.scope_value,
    l.actor, l.source_class, 'unmarked', l.units, l.digest, l.created_at
FROM loom.memory_refusals l
WHERE l.kind = 'literal' AND l.units > 8
    AND NOT EXISTS (SELECT 1 FROM loom.memory_refusals m
        WHERE (m.org, m.scope_kind, m.scope_value, m.user_id, m.kind, m.units, m.digest)
            = (l.org, l.scope_kind, l.scope_value, l.user_id, 'anchored', l.units, l.digest))
ON CONFLICT DO NOTHING;
