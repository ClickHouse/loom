-- The tag the server mints for each call (`server/core/request_ids.py`), 128 random bits
-- its ClickHouse statements carry as 32 hex digits, the third word of `log_comment`.
-- `cost.summary` joins a ledger row's compute by it, since no caller chooses it, where the
-- request id can be the caller's `X-Request-Id`. Stored as a `UUID`, 16 bytes a row. A row
-- written without it reads the zero UUID and joins no statement.
ALTER TABLE loom.agent_events
    ADD COLUMN IF NOT EXISTS `call_tag` UUID AFTER `request_id`;
ALTER TABLE loom.agent_events_private
    ADD COLUMN IF NOT EXISTS `call_tag` UUID AFTER `request_id`;
