-- An org admin's consent for a bot to read as the members of one group, and a member's
-- opt-out of a bot's group consents, as rows of loom.delegation_consents
-- (server/auth/consent.py). Every default reads as a person's own consent, so a row a build
-- that does not know the columns writes stays one. A group consent names no person and
-- keeps the admin who set it; an opt-out names the person and never ends on its own.
-- This file also raises the build's schema version past the first build that reads a
-- consent by its kind and checks, on every request, that a group-consent token's person is
-- still in the group (ADMIN_CONSENT_MIGRATION): group consents and opt-outs are written,
-- and a bot exchanges a person assertion for a member's token, only once every live process
-- runs this version (machines.fleet_at). An older build reads every row as a person's own.
ALTER TABLE loom.delegation_consents
    -- 'person', 'admin_group' or 'opt_out'
    ADD COLUMN IF NOT EXISTS `kind` LowCardinality(String) DEFAULT 'person',
    -- the group a group consent covers, as a group grant names it (no `group:`)
    ADD COLUMN IF NOT EXISTS `group_name` String DEFAULT '',
    -- who set a group consent, or the person who opted out; '' for a person's own consent
    ADD COLUMN IF NOT EXISTS `granted_by` String DEFAULT '';
