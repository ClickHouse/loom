-- The chat app's turn store. Rows hold platform ids, enums, counts and times, never
-- message, question, answer or note text.
CREATE TABLE IF NOT EXISTS chat_turns (
    -- sha256(platform, workspace, conversation, message_key): one post delivered as a
    -- mention and as a direct-message event is one row.
    turn_id          text PRIMARY KEY,
    platform         text NOT NULL,
    workspace        text NOT NULL,
    conversation     text NOT NULL,
    -- The thread root's key in a thread, the message's own key at the top of a channel,
    -- '' at the top of a direct conversation: the scope turns are ordered in.
    thread_key       text NOT NULL,
    message_key      text NOT NULL,
    requester        text NOT NULL,          -- platform user id: ordering and forget key
    event_kind       text NOT NULL CHECK (event_kind IN ('mention', 'direct', 'follow_up', 'edit', 'automation')),
    state            text NOT NULL CHECK (state IN ('stored', 'admitted', 'running', 'posted', 'failed', 'dead')),
    delivery         text NOT NULL DEFAULT 'thread' CHECK (delivery IN ('thread', 'asker')),
    attempts         integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    posted_at        timestamptz NOT NULL,   -- the platform's message time: the order
    next_attempt_at  timestamptz NOT NULL DEFAULT now(),
    -- When the turn's current wait for a slot began: put sets it, requeue, reap and
    -- replay restart it, the picks and mark_admitted keep it, settle clears it, and a
    -- turn that ends restarts it on the requester's later open turns in the thread.
    queued_since     timestamptz,
    lease_holder     text NOT NULL DEFAULT '',
    lease_until      timestamptz,
    run_id           text NOT NULL DEFAULT '',
    request_id       text NOT NULL DEFAULT '',
    outcome          text NOT NULL DEFAULT '',
    reason           text NOT NULL DEFAULT '',
    marks            jsonb NOT NULL DEFAULT '{}',   -- platform ids only
    dm_conversation  text NOT NULL DEFAULT '',
    dm_message_key   text NOT NULL DEFAULT '',
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
-- Both picks: open turns, oldest message first.
CREATE INDEX IF NOT EXISTS chat_turns_open ON chat_turns (posted_at, turn_id)
    WHERE state IN ('stored', 'admitted');
-- The order rule: the earlier open turns of one requester in one thread.
CREATE INDEX IF NOT EXISTS chat_turns_thread
    ON chat_turns (platform, workspace, conversation, thread_key, requester, posted_at)
    WHERE state IN ('stored', 'admitted', 'running');
-- forget --person, with or without --workspace.
CREATE INDEX IF NOT EXISTS chat_turns_requester ON chat_turns (platform, requester, workspace, created_at);
CREATE INDEX IF NOT EXISTS chat_turns_dm ON chat_turns (platform, workspace, dm_conversation, dm_message_key)
    WHERE dm_message_key <> '';
-- Running turns whose lease lapsed.
CREATE INDEX IF NOT EXISTS chat_turns_leases ON chat_turns (lease_until) WHERE state = 'running';
-- The daily retention sweep.
CREATE INDEX IF NOT EXISTS chat_turns_created ON chat_turns (created_at);
CREATE INDEX IF NOT EXISTS chat_turns_dead ON chat_turns (updated_at) WHERE state = 'dead';

-- A feedback click kept here when the server cannot record it: one per (run, voter).
CREATE TABLE IF NOT EXISTS chat_feedback_fallback (
    run_id      text NOT NULL,
    voter       text NOT NULL,               -- platform user id
    platform    text NOT NULL,
    workspace   text NOT NULL,
    value       text NOT NULL CHECK (value IN ('correct', 'unsure', 'wrong', 'partly_correct')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, voter)
);
CREATE INDEX IF NOT EXISTS chat_feedback_voter ON chat_feedback_fallback (platform, voter, workspace);
CREATE INDEX IF NOT EXISTS chat_feedback_created ON chat_feedback_fallback (created_at);

-- The store's schema version and the daily jobs' claims.
CREATE TABLE IF NOT EXISTS chat_app_meta (
    key         text PRIMARY KEY,
    value       text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
