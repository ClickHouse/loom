-- The Postgres store's delegation tables, checks and indexes, with times as fixed-width
-- ISO-8601 UTC TEXT.
CREATE TABLE IF NOT EXISTS chat_delegation (
    platform    TEXT NOT NULL,
    workspace   TEXT NOT NULL,
    requester   TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (platform, requester, workspace, key)
) STRICT;
CREATE INDEX IF NOT EXISTS chat_delegation_verifiers ON chat_delegation (updated_at)
    WHERE key LIKE 'verifier:%';

CREATE TABLE IF NOT EXISTS chat_prompts (
    platform    TEXT NOT NULL,
    workspace   TEXT NOT NULL,
    requester   TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('consent', 'renewal', 'connect')),
    target      TEXT NOT NULL,
    sent_at     TEXT NOT NULL,
    PRIMARY KEY (platform, requester, workspace, kind, target)
) STRICT;
CREATE INDEX IF NOT EXISTS chat_prompts_sent ON chat_prompts (sent_at);
