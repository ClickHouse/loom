-- The chat app's turn store in one SQLite file, for exactly one replica. The tables,
-- checks and indexes are the Postgres store's. A time is TEXT holding fixed-width
-- ISO-8601 UTC (%Y-%m-%dT%H:%M:%S.%fZ), so comparing the strings compares the times,
-- and the store passes every time itself.
CREATE TABLE IF NOT EXISTS chat_turns (
    turn_id          TEXT PRIMARY KEY,
    platform         TEXT NOT NULL,
    workspace        TEXT NOT NULL,
    conversation     TEXT NOT NULL,
    thread_key       TEXT NOT NULL,
    message_key      TEXT NOT NULL,
    requester        TEXT NOT NULL,
    event_kind       TEXT NOT NULL CHECK (event_kind IN ('mention', 'direct', 'follow_up', 'edit', 'automation')),
    state            TEXT NOT NULL CHECK (state IN ('stored', 'admitted', 'running', 'posted', 'failed', 'dead')),
    delivery         TEXT NOT NULL DEFAULT 'thread' CHECK (delivery IN ('thread', 'asker')),
    attempts         INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    posted_at        TEXT NOT NULL,
    next_attempt_at  TEXT NOT NULL,
    queued_since     TEXT,
    lease_holder     TEXT NOT NULL DEFAULT '',
    lease_until      TEXT,
    run_id           TEXT NOT NULL DEFAULT '',
    request_id       TEXT NOT NULL DEFAULT '',
    outcome          TEXT NOT NULL DEFAULT '',
    reason           TEXT NOT NULL DEFAULT '',
    marks            TEXT NOT NULL DEFAULT '{}',
    dm_conversation  TEXT NOT NULL DEFAULT '',
    dm_message_key   TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS chat_turns_open ON chat_turns (posted_at, turn_id)
    WHERE state IN ('stored', 'admitted');
CREATE INDEX IF NOT EXISTS chat_turns_thread
    ON chat_turns (platform, workspace, conversation, thread_key, requester, posted_at)
    WHERE state IN ('stored', 'admitted', 'running');
CREATE INDEX IF NOT EXISTS chat_turns_requester ON chat_turns (platform, requester, workspace, created_at);
CREATE INDEX IF NOT EXISTS chat_turns_dm ON chat_turns (platform, workspace, dm_conversation, dm_message_key)
    WHERE dm_message_key <> '';
CREATE INDEX IF NOT EXISTS chat_turns_leases ON chat_turns (lease_until) WHERE state = 'running';
CREATE INDEX IF NOT EXISTS chat_turns_created ON chat_turns (created_at);
CREATE INDEX IF NOT EXISTS chat_turns_dead ON chat_turns (updated_at) WHERE state = 'dead';

CREATE TABLE IF NOT EXISTS chat_feedback_fallback (
    run_id      TEXT NOT NULL,
    voter       TEXT NOT NULL,
    platform    TEXT NOT NULL,
    workspace   TEXT NOT NULL,
    value       TEXT NOT NULL CHECK (value IN ('correct', 'unsure', 'wrong', 'partly_correct')),
    created_at  TEXT NOT NULL,
    PRIMARY KEY (run_id, voter)
) STRICT;
CREATE INDEX IF NOT EXISTS chat_feedback_voter ON chat_feedback_fallback (platform, voter, workspace);
CREATE INDEX IF NOT EXISTS chat_feedback_created ON chat_feedback_fallback (created_at);

CREATE TABLE IF NOT EXISTS chat_app_meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
) STRICT;
