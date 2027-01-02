-- loom:online-index loom.memory_journal_by_key ON loom.memory_journal (org, namespace, memory_key, agent, user_id, session_id)
CREATE INDEX CONCURRENTLY memory_journal_by_key ON loom.memory_journal
USING btree (org COLLATE "C", namespace COLLATE "C", memory_key COLLATE "C", agent COLLATE "C",
    user_id COLLATE "C", session_id COLLATE "C");
