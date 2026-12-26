-- A subject's revocation in one org (/v1/admin/revoke_subject, loom revoke-token --subject
-- --org) and its cutoff, under kinds of their own keyed '<org>/<subject>', which the token
-- check compares with the token's org (server/auth/revocation.py, IN_ORG_PREFIX). A row of
-- the other kinds is left as it is: a subject's own row holds in every org.
ALTER TABLE loom.revoked_tokens DROP CONSTRAINT IF EXISTS revoked_tokens_kind_check;
ALTER TABLE loom.revoked_tokens ADD CONSTRAINT revoked_tokens_kind_check
    CHECK (kind IN (
        'subject_or_jti', 'cutoff', 'scim', 'org_admin', 'org_scim', 'in_org', 'in_org_cutoff'
    ));
