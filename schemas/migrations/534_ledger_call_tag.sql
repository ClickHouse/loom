-- The tag the server mints for each call (`server/core/request_ids.py`), which the call's
-- ClickHouse statements carry as the third word of `log_comment`. `cost.summary` joins a
-- ledger row's compute by it, since no caller chooses it, where the request id is the
-- caller's `X-Request-Id`. A row written without it reads '' and joins no statement.
ALTER TABLE loom.agent_events
    ADD COLUMN IF NOT EXISTS `call_tag` String DEFAULT '' AFTER `request_id`;
ALTER TABLE loom.agent_events_private
    ADD COLUMN IF NOT EXISTS `call_tag` String DEFAULT '' AFTER `request_id`;
