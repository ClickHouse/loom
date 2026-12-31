-- Consented delegation: a person's refresh grant and PKCE verifier, and the private lines
-- sent to a person at most once per interval. Neither table holds message text.
CREATE TABLE IF NOT EXISTS chat_delegation (
    platform    text NOT NULL,
    workspace   text NOT NULL,
    -- The platform member id the row was written for: forget --person deletes by it.
    requester   text NOT NULL,
    -- 'grant:<person>' or 'verifier:<person>', <person> the asker's verified email.
    key         text NOT NULL,
    value       text NOT NULL,               -- a refresh grant or a PKCE verifier
    updated_at  timestamptz NOT NULL,
    -- forget --person, with or without --workspace, reads this key's prefix.
    PRIMARY KEY (platform, requester, workspace, key)
);
-- The daily sweep of verifiers no consent link has used for a day.
CREATE INDEX IF NOT EXISTS chat_delegation_verifiers ON chat_delegation (updated_at)
    WHERE key LIKE 'verifier:%';

CREATE TABLE IF NOT EXISTS chat_prompts (
    platform    text NOT NULL,
    workspace   text NOT NULL,
    requester   text NOT NULL,               -- platform user id
    kind        text NOT NULL CHECK (kind IN ('consent', 'renewal', 'connect')),
    target      text NOT NULL,               -- 'consent', 'renewal' or a source id
    sent_at     timestamptz NOT NULL,
    PRIMARY KEY (platform, requester, workspace, kind, target)
);
-- The daily sweep.
CREATE INDEX IF NOT EXISTS chat_prompts_sent ON chat_prompts (sent_at);
