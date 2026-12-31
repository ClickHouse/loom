-- One org's SSO links, read by org. `loom.sso_links` is sorted by `email`, so a read of an
-- org's links (a verified-email check, a reader's contact rows, a released account's
-- links) read every org's. Its `by_namespace` projection (migration 187) holds the key
-- columns alone, and FINAL reads no projection, so those reads get a copy of the columns
-- they take, sorted by the org, and fold each key's versions themselves
-- (`grant_sql.org_links_sql`). The table already carries the two settings a projection
-- needs (migration 187).
--
-- MATERIALIZE writes the projection into the parts stored before this file; parts
-- written after ADD carry it from their insert. Every statement can run again.
ALTER TABLE loom.sso_links ADD PROJECTION IF NOT EXISTS by_org
(
    SELECT org, namespace, email, linked, version, hosted_domain, issuer
    ORDER BY org, namespace, email
);

ALTER TABLE loom.sso_links MATERIALIZE PROJECTION by_org;
