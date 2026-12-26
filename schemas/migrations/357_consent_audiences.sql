-- The audiences a consent binds its delegation tokens to (server/auth/consent.py):
-- `group:<id>`, `everyone` or `public`, from the signed consent link; [] binds none, and a
-- token under the consent reads as the person. A consent link that names audiences, and a
-- token bound to one, are served only once every live process runs this migration
-- (CONSENT_AUDIENCES_MIGRATION, machines.fleet_at): an older build would approve such a
-- link for the person alone, renew the consent without its audiences, or mint an unbound
-- token under a consent that binds.
ALTER TABLE loom.delegation_consents
    ADD COLUMN IF NOT EXISTS `audiences` Array(String) DEFAULT [] AFTER `ns_roles`;
