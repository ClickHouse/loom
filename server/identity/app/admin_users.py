"""admin.users handler — org-wide membership rollup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Final

from clickhouse_connect.driver.external import ExternalData

from server.auth import alias_rows, fail_closed, reach
from server.auth.authz import org_reach
from server.auth.context import (
    OrgScopeFilter,
    current_auth,
    listing_hidden_from,
    resolve_org_scope,
)
from server.auth.login import platform_roles
from server.auth.namespace_labels import LabelStateUnavailable
from server.auth.personal_namespace import PROVISIONED_NAMESPACE_PREFIX
from server.core import audit_label, ch_params, org_admins, pg, pg_grants, pg_mirrors
from server.core.ch import CHClient, get_client, uncounted_in_request
from server.core.ch_params import none_of
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.errors import BackendUnavailableError
from server.core.grant_sql import UNENDED_GRANT, VERIFIED_EMAIL_SQL
from server.core.principals import (
    EVERYONE,
    HUMAN_PREFIX,
    PLATFORM,
    PRINCIPAL_PREFIXES,
    SERVICE_ACCOUNT,
    actor_for,
)
from server.identity.api.models_admin_users import (
    AdminUsersInput,
    AdminUsersOutput,
    UserNamespaceGrant,
    UserSummary,
)
from server.identity.api.models_aliases import PersonAlias
from server.identity.app import person_aliases
from server.identity.app.restricted_access import note_restricted_access
from server.memory.domain import trust
from server.observability import degradations
from server.observability.store.erasure_audit import erasure_rows_shown

# A namespace row that shows its owner is a person: a contact email or a password on it,
# or the namespace Loom provisions for a person's token (`personal-…`), which a service
# account's never gets. A person granted before their first call has no such row, so no
# row is no evidence either way.
_PERSON_ROW = (
    "(contact_email != '' OR password_hash != '' OR startsWith(namespace, {personal:String}))"
)
# The listing without service accounts leaves out, by form, the subjects that are no
# person's account: the service accounts Loom makes (`sa:…`), the grant principals of
# collections (`user:`, `group:`, `agent:`, `everyone`) and the deployment's operators
# (`platform:`, which `org.platform_grants` lists). The form is the one evidence a
# statement can filter on, so every other subject lists, a custom subject `loom mint-token`
# gave a service-account token (`ci-bot`) too. The forms are Loom's constants. `platform:`
# is matched in any case, as `principals.is_platform` reads it: a row granted before the
# form was reserved may spell it in another case.
_LEFT_OUT_FORMS = (SERVICE_ACCOUNT, *PRINCIPAL_PREFIXES)
_LISTED_BY_DEFAULT = (
    f" AND subject != '{EVERYONE}'"
    + "".join(f" AND NOT startsWith(subject, '{form}')" for form in _LEFT_OUT_FORMS)
    + f" AND NOT startsWith(lowerUTF8(subject), '{PLATFORM}')"
)


def _memberships(where: str, where_owner: str) -> str:
    """Every (subject, namespace, role) the org knows about, from two sources: the
    grants table does not always carry the owner (owners get implicit admin via the
    namespace row). `where` narrows the grants, `where_owner` the owners; both carry
    `_narrow_and_note`'s fragment, so neither half holds a row of a restricted
    namespace the caller may not read, and for a caller the listing scopes (every caller
    but the access administrator, `_administers_listing`) the terms of its org scope, so
    neither holds a row of a namespace an org-wide `audit.list` by it does not read."""
    return f"""
        SELECT subject, namespace, toString(role) AS role, granted_at, pending_role,
               0 AS is_owner
        FROM loom.namespace_grants FINAL
        WHERE org = {{org:String}} AND {UNENDED_GRANT}{where}

        UNION ALL

        SELECT owner_email AS subject, namespace, 'admin' AS role,
               created_at AS granted_at, '' AS pending_role, 1 AS is_owner
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} AND active = 1 AND owner_email != ''{where_owner}
    """


async def _narrow_and_note(
    input: AdminUsersInput,
) -> tuple[str, dict[str, Any], list[str]] | None:
    """Narrows the listing and writes the op's one row. It answers the WHERE fragment both
    halves of `_memberships` take, with its parameters, and the namespaces it hides, which
    `_pg_page` binds as one array: the fragment leaves out the restricted namespaces the
    caller may not read, those whose default label the request does not hold and, with a
    namespace named, every other one. A call that names a restricted namespace the caller
    may read writes its `namespace.restricted_access` audit row here, before the read. None
    when the restricted set cannot be read, noted as `identity: restricted_unread`.

    Naming a hidden namespace matches no row, as a name the org does not hold: a refusal
    would tell a token whose claim does not cover the name that it exists.
    """
    hidden = await listing_hidden_from(input.org)
    if hidden == ["*"]:
        # The answer lists no user; the note tells it from an org that has none.
        degradations.partial("identity", "restricted_unread")
        return None
    # Always bound, empty included, so every caller whose list fits one parameter sends
    # one statement text. Named apart from the org scope's `ns_hidden`, which the listing
    # of a caller it scopes binds beside it (`_clickhouse_page`).
    not_hidden, bound = none_of("namespace", hidden, "ns_unlisted")
    where = f" AND {not_hidden}"
    params: dict[str, Any] = dict(bound)
    if input.namespace:
        where += " AND namespace = {ns:String}"
        params["ns"] = input.namespace
        if input.namespace not in hidden:
            await note_restricted_access(
                current_auth(),
                op="admin.users",
                org=input.org,
                namespace=input.namespace,
                transport="op",
            )
    return where, params, hidden


def _pg_memberships(where: str) -> str:
    """`_memberships` on the Postgres heads, both legs narrowed by `where`."""
    return f"""
        SELECT subject, namespace, role, granted_at, pending_role, 0 AS is_owner
        FROM loom.namespace_grants
        WHERE org = $1 AND {UNENDED_GRANT}{where}
        UNION ALL
        SELECT owner_email COLLATE "C" AS subject, namespace, 'admin' AS role,
               created_at AS granted_at, '' AS pending_role, 1 AS is_owner
        FROM loom.namespaces
        WHERE org = $1 AND active AND owner_email <> ''{where.replace("subject", "owner_email")}
    """


# `_LISTED_BY_DEFAULT` on the Postgres head.
_PG_LISTED_BY_DEFAULT = (
    f" AND subject <> '{EVERYONE}'"
    + "".join(f" AND NOT starts_with(subject, '{form}')" for form in _LEFT_OUT_FORMS)
    + f" AND NOT starts_with(lower(subject), '{PLATFORM}')"
)


async def _pg_page(
    input: AdminUsersInput, after: str, hidden: list[str], scope: OrgScopeFilter | None
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """The page's subjects (one more than the limit), the total, and the page's rows, with
    the `hidden` namespaces left out as `_narrow_and_note`'s fragment leaves them out and,
    where the listing takes the caller's org `scope` (every caller but the access
    administrator, `_administers_listing`), its terms (`OrgScopeFilter.pg_terms`)."""
    args = pg.Args(input.org, hidden, input.namespace or "")
    where = " AND namespace <> ALL($2::text[]) AND ($3 = '' OR namespace = $3)"
    if scope is not None:
        where += "".join(f" AND {term}" for term in scope.pg_terms(args))
    everyone = _pg_memberships(where)
    humans = "" if input.include_service_accounts else _PG_LISTED_BY_DEFAULT
    paged = pg.Args(*args.values)
    picked = await pg.fetch_rows(
        f"SELECT DISTINCT subject FROM ({everyone}) AS m WHERE subject > {paged(after)}{humans}"
        f" ORDER BY subject LIMIT {paged(input.limit + 1)}",
        *paged.values,
    )
    counted = await pg.fetch_rows(
        f"SELECT count(DISTINCT subject) AS n FROM ({everyone}) AS m WHERE true{humans}",
        *args.values,
    )
    page = [str(r["subject"]) for r in picked[: input.limit]]
    rows: list[dict[str, Any]] = []
    if page:
        of_page = pg.Args(*args.values)
        rows = await pg.fetch_rows(
            _pg_memberships(f"{where} AND subject = ANY({of_page(page)}::text[])"),
            *of_page.values,
        )
    return picked, int(counted[0]["n"]) if counted else 0, rows


async def _clickhouse_page(
    ch: CHClient,
    input: AdminUsersInput,
    after: str,
    ns_filter: str,
    ns_params: dict[str, Any],
    scope: OrgScopeFilter | None,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """`_pg_page` on ClickHouse: narrowed by `_narrow_and_note`'s fragment and, where the
    listing takes the caller's org `scope`, by its terms (`OrgScopeFilter.where`)."""
    if scope is not None:
        ns_filter, ns_params = ns_filter + scope.where, {**ns_params, **scope.params}
    params: dict[str, Any] = {
        "org": input.org,
        "after": after,
        "lim": input.limit + 1,
        **ns_params,
    }
    everyone = _memberships(ns_filter, ns_filter)
    humans = "" if input.include_service_accounts else _LISTED_BY_DEFAULT

    with pg_mirrors.reading(pg_mirrors.orgs([input.org])):
        picked = await ch.query_all(
            f"""
            SELECT DISTINCT subject FROM ({everyone})
            WHERE subject > {{after:String}} {humans}
            ORDER BY subject
            LIMIT {{lim:UInt32}}
            """,
            params=params,
        )
        counted = await ch.query_all(
            f"SELECT uniqExact(subject) AS n FROM ({everyone}) WHERE 1 {humans}", params=params
        )
        page = [str(r["subject"]) for r in picked[: input.limit]]
        rows: list[dict[str, Any]] = []
        if page:
            rows = await ch.query_all(
                _memberships(
                    ns_filter + " AND subject IN {page:Array(String)}",
                    ns_filter + " AND owner_email IN {page:Array(String)}",
                ),
                params={**params, "page": page},
            )
    return picked, int(counted[0]["n"]) if counted else 0, rows


def _administers_listing(org: str) -> bool:
    """Whether the listing of `org` is its access administrator's, which leaves out only
    what `_narrow_and_note` leaves out: an org admin's own token of `org` (`authz.org_reach`)
    under no narrowed audience, or auth off. Access administration lets that token list who
    has access on every namespace of its org but a personal collection (`grants.list`),
    the collections and repositories it does not read included. Any other token, an org
    admin's third-party session or child token whose claim is `*` included, and every
    caller under a narrowed audience, is listed only what its org scope admits."""
    auth = current_auth()
    return auth is None or (org_reach(auth, org) and not reach.narrowed())


async def _listing_scope(
    org: str,
) -> tuple[OrgScopeFilter | None, LabelStateUnavailable | None]:
    """`_account_scope`, or None and why where the label state, the collections' included,
    cannot be read, for the access administrator's listing (`_administers_listing`): it
    does not take the scope, so it is listed as it is and the contacts and last activity
    are withheld. Any other caller is listed only what the scope admits, which cannot then
    be told, so the error raises (503)."""
    try:
        return await _account_scope(org), None
    except LabelStateUnavailable as e:
        if not _administers_listing(org):
            raise
        return None, e


async def _account_scope(org: str) -> OrgScopeFilter:
    """The namespaces of `org` whose rows give an account's contacts and last activity:
    those an org-wide `audit.list` by the caller reads (`context.resolve_org_scope`). A
    caller that reads the org whole reads every one but the restricted namespaces the gate
    refuses it, the repositories its reach does not cover, the namespaces its claim names
    that the gate refuses it, those whose default label the request does not hold, the
    collections it cannot read and the reserved names; any other caller, the namespaces it
    reads (`context.rollup_member_namespaces`); either under the request's narrowed
    audience. Raises BackendUnavailableError (503) where the scope left a namespace out
    because a read it needed failed (a grant, the restricted set or the repository
    registry), as the evidence pack's scope read does (`compliance_sections.in_scope`), and
    `LabelStateUnavailable` where the label state, the collections' included, cannot be
    read."""
    read = fail_closed.noting_failures(resolve_org_scope(org))
    (scope, cut), unverified = await fail_closed.noting_unverified(read)
    if cut or unverified:
        raise BackendUnavailableError(
            f"the namespaces of org {org} the caller reads could not be told"
        )
    return scope


async def _contacts(
    ch: CHClient, org: str, subjects: list[str], scope: OrgScopeFilter
) -> list[dict[str, Any]]:
    """Each subject's contact email, verified email, password presence and whether it is a
    person by its rows of the namespaces `scope` admits (`_PERSON_ROW`): a row of one the
    caller may not read tells nothing of its owner, and a scope that admits none reads
    nothing. Under Postgres from the registry's head within the org, with the links' head
    read by key, and counted. Under ClickHouse-only one statement that reads every account
    of the org and the org's SSO links, with the rest of their granules
    (`VERIFIED_EMAIL_SQL`), so inside a request it is private work and the request counts
    none of it, the org's own rows included, as with a grant fold; a failure still
    raises."""
    if not scope.accessible:
        return []
    if pg.enabled():
        args = pg.Args(org, pg.storable(subjects), PROVISIONED_NAMESPACE_PREFIX)
        scoped = "".join(f" AND {term}" for term in scope.pg_terms(args))
        return await pg.fetch_rows(
            """
            SELECT n.owner_email AS subject,
                   min(n.contact_email) FILTER (WHERE n.contact_email <> '') AS contact,
                   bool_or(n.password_hash <> '') AS has_pw,
                   min(n.contact_email) FILTER (WHERE n.contact_email <> '' AND {verified})
                       AS verified_email,
                   bool_or(n.contact_email <> '' OR n.password_hash <> ''
                           OR starts_with(n.namespace, $3)) AS person
            FROM loom.namespaces AS n
            WHERE n.org = $1 AND n.owner_email = ANY($2::text[]){scope}
            GROUP BY n.owner_email
            """.replace("{verified}", pg_grants.VERIFIED_EMAIL).replace("{scope}", scoped),
            *args.values,
        )
    sql = (
        """
        SELECT owner_email AS subject,
               -- An owner's other rows (a personal namespace) name no email.
               anyIf(contact_email, contact_email != '') AS contact,
               max(password_hash != '') AS has_pw,
               anyIf(contact_email, contact_email != '' AND {verified}) AS verified_email,
               max({person}) AS person
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND owner_email IN {subjects:Array(String)}{scope}
        GROUP BY owner_email
        """.replace("{verified}", VERIFIED_EMAIL_SQL)
        .replace("{person}", _PERSON_ROW)
        .replace("{scope}", scope.where)
    )
    params = {
        **scope.params,
        "org": org,
        "subjects": subjects,
        "personal": PROVISIONED_NAMESPACE_PREFIX,
    }
    with uncounted_in_request():
        return await ch.query_all(sql, params=params)


# not a setting: bounds the label lists and namespaces of rows of one document one read of
# the last activity judges; the docs state it. The read answers each label list or
# namespace the actors' rows carry in the namespaces the caller reads (`_account_scope`,
# `audit_label.COUNTED_KEY_SQL`), and at most one more than this, which tells that the
# bound was passed. The count takes every list and namespace of those rows, served or not,
# so a read passes it or not whatever the caller is served, and a row of a namespace it
# does not read counts for nothing.
ACTIVITY_LABEL_LISTS_MAX: Final = 50_000


class ActivityUnjudged(Exception):
    """The audit rows were not judged, so no last activity is answered: they carry more
    than `ACTIVITY_LABEL_LISTS_MAX` label lists and namespaces of rows of one document, or
    the caller's label scope cannot be read (`reason`)."""

    def __init__(self, reason: object) -> None:
        # The reason goes to `degradations`, which summarises an error; the text names none.
        super().__init__("the label lists and namespaces of the audit rows were not judged")
        self.reason = reason


async def _activity(
    ch: CHClient, org: str, scope: OrgScopeFilter, actors: list[str] | None = None
) -> list[dict[str, Any]]:
    """Each actor's last audit event in `org` that the current request is served, of
    `actors` alone when given, from audit_log.actor (the JWT principal), not
    agent_events.user_id (the end user the agent acts for, not the subject). An event
    records the bare subject or, as a memory write does, its `human:` or `process:` actor.
    Both statements read only the rows of the namespaces `scope` admits, none where it admits
    none, as an org-wide `audit.list` reads them (`audit.org_wide_scope`): a scope of the
    whole org also admits the erasure rows under `-` that name no namespace it leaves out
    (`erasure_rows_shown`), and a member's, which lists namespaces, none of them.

    The keys the actors' rows carry (`audit_label.COUNTED_KEY_SQL`: their label lists, and
    the namespaces of their rows of one document, which carry no label) are read first,
    and each is judged once, as `audit.list` judges the rows that carry it
    (`audit_label.served_keys`). Then each actor's newest row is taken among those whose
    key is served: a row the caller is not served, a row of one document in a namespace
    its label scope leaves a row of out, and the read of a per-item decision, move no
    actor's last event. The served lists travel as an external table. Raises
    `ActivityUnjudged` past `ACTIVITY_LABEL_LISTS_MAX` lists, served or not, where a last
    event taken over the lists a cut kept could be one the caller is not served or miss one
    it is, and where the label scope cannot be read. A failed statement raises as it is."""
    if not scope.accessible:
        return []
    erasures = ""
    erasure_params: dict[str, Any] = {}
    if scope.names is None:
        # A scope of the whole org holds a collection term unless auth is off, which reads
        # every collection.
        collections = None if current_auth() is None else scope.collections()
        erasures, erasure_params = erasure_rows_shown(org, scope.hidden, collections)
    where = f"org = {{org:String}}{scope.where}{erasures}" + (
        "" if actors is None else " AND actor IN {actors:Array(String)}"
    )
    params: dict[str, Any] = {**scope.params, **erasure_params, "org": org}
    if actors is not None:
        params["actors"] = actors
    lists = await ch.query_all(
        f"SELECT DISTINCT {audit_label.COUNTED_KEY_SQL} AS labels FROM loom.audit_log"
        f" WHERE {where} LIMIT {{lists:UInt32}}",
        params={**params, **audit_label.COUNTED_KEY_PARAMS, "lists": ACTIVITY_LABEL_LISTS_MAX + 1},
    )
    if len(lists) > ACTIVITY_LABEL_LISTS_MAX:
        raise ActivityUnjudged("past_bound")
    try:
        shown = await audit_label.served_keys(org, (str(r["labels"]) for r in lists))
    except LabelStateUnavailable as e:
        raise ActivityUnjudged(e) from e
    return await ch.query_all(
        "SELECT actor, max(ts) AS last_active FROM loom.audit_log"
        f" WHERE {where} AND {audit_label.COUNTED_KEY_SQL} IN (SELECT labels FROM served)"
        " GROUP BY actor",
        params={**params, **audit_label.COUNTED_KEY_PARAMS},
        external_data=ExternalData(**ch_params.column_file("served", "labels", sorted(shown))),
    )


async def _last_active(
    ch: Any, org: str, subjects: list[str], scope: OrgScopeFilter
) -> tuple[dict[str, Any], set[str]] | None:
    """Each subject's last audit event the caller is served (`_activity`) in the namespaces
    `scope` admits, under either form its actor takes. Also the subjects with a served
    `human:` row there: a person's token made it. None, neither answered, where the rows
    were not judged (`ActivityUnjudged`), noted as `identity: last_active_unread`."""
    actors = [
        *subjects,
        *(actor_for(s, is_service_account=sa) for s in subjects for sa in (False, True)),
    ]
    try:
        rows = await _activity(ch, org, scope, actors)
    except ActivityUnjudged as e:
        degradations.partial("identity", "last_active_unread", e.reason)
        return None
    known = set(subjects)
    last: dict[str, Any] = {}
    people: set[str] = set()
    for r in rows:
        actor = str(r["actor"])
        subj = actor if actor in known else trust.subject_of(actor)
        if subj and (subj not in last or r["last_active"] > last[subj]):
            last[subj] = r["last_active"]
        if subj and actor.startswith(HUMAN_PREFIX):
            people.add(subj)
    return last, people


async def last_active_by_subject(org: str) -> dict[str, datetime] | None:
    """Every subject's last audit event in `org`, the `last_active` `admin.users` lists for
    the subjects of a page (`_last_active`), read for every actor of the org at once,
    whatever number of people a reader then looks up, in the namespaces the listing reads
    it from (`_account_scope`). A subject with none is left out. None where the listing
    withholds it: the rows not judged (`ActivityUnjudged`), or, for the access
    administrator (`_administers_listing`), the label state, the collections' included,
    unread. For any other caller that state unread raises `LabelStateUnavailable` (503), as
    `admin.users` answers it (`_listing_scope`). Raises BackendUnavailableError (503) where
    the namespaces the caller reads cannot be told otherwise (a grant, the restricted set
    or the repository registry unread), as the evidence pack's scope read
    (`compliance_sections.in_scope`) refuses then."""
    scope, _unread = await _listing_scope(org)
    if scope is None:
        return None
    try:
        found = await _activity(get_client(), org, scope)
    except ActivityUnjudged:
        return None
    last: dict[str, datetime] = {}
    for r in found:
        # The subject of a `human:` or `process:` actor, else the bare subject some events
        # write (a pipeline's own actor, which names no subject, is kept as it is).
        subj = trust.subject_of(str(r["actor"])) or str(r["actor"])
        if subj not in last or r["last_active"] > last[subj]:
            last[subj] = r["last_active"]
    return last


def _is_service_account(subject: str, person: bool) -> bool | None:
    """True for a subject of the service-account form, False for one with evidence of a
    person, None without evidence either way."""
    if subject.startswith(SERVICE_ACCOUNT):
        return True
    return False if person else None


async def handle_admin_users(input: AdminUsersInput) -> AdminUsersOutput:
    """Aggregate subjects from namespace_grants + namespaces.owner_email,
    join in last-active from the audit log, mark configured platform
    admins and the org's org admins. ORG_ADMIN at the wire surface; the
    deployment's platform-admin list (operator identities across every org)
    goes only to a platform admin.

    Pages in subject order: a page reads only its own subjects' rows, and
    `next_cursor` resumes after the last one.

    No grant, pending request or owner row of a restricted namespace the caller may not
    read is listed or counted, and a call that names one is answered as a call that
    names a namespace with no members. With the restricted set unread, no user is listed
    and `degraded` names `identity: restricted_unread`. Any caller but the org's access
    administrator, an org admin's own token under no narrowed audience, is listed and
    counted only the memberships of the namespaces an org-wide `audit.list` by it reads
    (`_administers_listing`), and none where those are none.

    A user's contact email, password flag and the evidence of a person come only from the
    rows of the namespaces an org-wide `audit.list` by the caller reads (`_account_scope`):
    its namespace rows (`_contacts`), and of its audit rows those the caller is served
    (`_last_active`), which give its `last_active` too. Where the audit rows cannot be
    judged, no user has a `last_active` or the evidence they give,
    `total_active_last_7d` is null, and `degraded` names `identity: last_active_unread`.
    Where the collections the caller reads cannot be told, no user has a contact email, a
    password flag or any evidence of a person either, and `degraded` also names
    `identity: contacts_unread`; for a caller the listing scopes that answers 503, as its
    listing cannot be told (`_listing_scope`). Where a read the scope needs fails otherwise
    (a grant or the repository registry), it answers 503.
    """
    from server.settings import settings as _settings

    ch = get_client()
    platform_admins = sorted(_settings.platform_admins_set) if _sees_platform_admins() else []
    cursor_scope = (
        "admin.users",
        input.org,
        input.namespace or "",
        str(input.include_service_accounts),
    )
    after = decode_bound_key(input.cursor, cursor_scope) if input.cursor else ""
    narrowed = await _narrow_and_note(input)
    if narrowed is None:
        # not a setting: `total` counts the users listed, none with the restricted set unread
        return AdminUsersOutput(users=[], total=0, platform_admins_configured=platform_admins)
    ns_filter, ns_params, hidden = narrowed
    # One scope gives the listing of a caller it scopes, the contacts and the last activity,
    # so each answers from the same namespaces.
    account_scope, unread = await _listing_scope(input.org)
    # Every listing but the access administrator's keeps to the caller's scope, both halves
    # and `total`; a scope that admits no namespace holds no term, so that listing is empty.
    listing = None if _administers_listing(input.org) else account_scope
    if listing is not None and not listing.accessible:
        return AdminUsersOutput(users=[], total=0, platform_admins_configured=platform_admins)
    if pg.enabled():
        picked, total, rows = await _pg_page(input, after, hidden, listing)
    else:
        picked, total, rows = await _clickhouse_page(
            ch, input, after, ns_filter, ns_params, listing
        )
    page = [str(r["subject"]) for r in picked[: input.limit]]
    by_subject = _by_subject(rows)
    subjects = list(by_subject.keys())
    judged, contact_map = await _evidence(ch, input.org, subjects, account_scope, unread)
    last_active_map, people = judged or ({}, set())

    kept = org_admins.kept()
    org_admin_subjects = await org_admins.admins(input.org) if subjects and kept else set()
    aliases_of: dict[str, list[PersonAlias]] = {}
    for row in await alias_rows.own(input.org, subjects, ch=ch):
        aliases_of.setdefault(row.person.lower(), []).append(person_aliases.entry(row))
    users: list[UserSummary] = []
    for subj in sorted(by_subject.keys()):
        grants = by_subject[subj]
        info = contact_map.get(subj, {})
        contact = str(info.get("contact_email", ""))
        # The rule an SSO sign-in applies (`platform_roles`): a handle entry matches the
        # subject, an email entry a verified address only. A password sign-in carries no
        # verified email, so a linked account listed by email is admin over SSO only.
        verified = str(info.get("verified_email", ""))
        is_admin = "platform_admin" in platform_roles(subj, verified_email=verified)
        users.append(
            UserSummary(
                subject=subj,
                contact_email=contact,
                grants=[
                    UserNamespaceGrant(
                        namespace=g["namespace"],
                        role=str(g["role"]),
                        is_owner=bool(g["is_owner"]),
                        granted_at=g.get("granted_at"),
                        pending_role=(str(g["pending_role"]) or None)
                        if g.get("pending_role")
                        else None,
                    )
                    for g in sorted(grants.values(), key=lambda x: x["namespace"])
                ],
                is_platform_admin=is_admin,
                is_org_admin=subj in org_admin_subjects if kept else None,
                last_active=last_active_map.get(subj),
                has_password_auth=bool(info.get("has_pw")),
                is_service_account=_is_service_account(
                    subj, bool(info.get("person")) or subj in people
                ),
                aliases=aliases_of.get(subj.lower(), []),
            )
        )
    # Counts over the page, matching what's rendered.
    pending_count = sum(1 for u in users for g in u.grants if g.pending_role)
    seven_days = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=7)
    active_count = (
        None
        if judged is None
        else sum(
            1 for u in users if u.last_active and u.last_active.replace(tzinfo=None) >= seven_days
        )
    )
    next_cursor = None
    if len(picked) > input.limit:
        next_cursor = encode_bound_key(cursor_scope, page[-1])
    return AdminUsersOutput(
        users=users,
        total=total,
        next_cursor=next_cursor,
        truncated=next_cursor is not None,
        total_pending_elevations=pending_count,
        total_active_last_7d=active_count,
        platform_admins_configured=platform_admins,
        org_admin_count=len(org_admin_subjects) if kept and subjects else None,
    )


def _by_subject(rows: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """The page's membership rows by subject, then namespace: one row a (subject,
    namespace), the owner row over a grant row where both exist."""
    by_subject: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        existing = by_subject.setdefault(str(r["subject"]), {})
        ns = str(r["namespace"])
        prev = existing.get(ns)
        if prev is None or (r["is_owner"] and not prev["is_owner"]):
            existing[ns] = r
    return by_subject


async def _evidence(
    ch: CHClient,
    org: str,
    subjects: list[str],
    scope: OrgScopeFilter | None,
    unread: LabelStateUnavailable | None,
) -> tuple[tuple[dict[str, Any], set[str]] | None, dict[str, dict[str, Any]]]:
    """The page's last activity as `_last_active` judges it, and each account's contact
    email, password flag, verified email and person flag from its namespace rows
    (`_contacts`), both read through `scope`. With no scope, where the collections the
    caller reads cannot be told, neither is read: no last activity (None) and no contacts,
    noted as `identity: last_active_unread` and `identity: contacts_unread`."""
    if not subjects:
        return ({}, set()), {}
    if scope is None:
        degradations.partial("identity", "last_active_unread", unread)
        degradations.partial("identity", "contacts_unread", unread)
        return None, {}
    judged = await _last_active(ch, org, subjects, scope)
    contacts = {
        str(r["subject"]): {
            "contact_email": str(r.get("contact") or ""),
            "has_pw": bool(r.get("has_pw") or False),
            "verified_email": str(r.get("verified_email") or ""),
            "person": bool(r.get("person") or False),
        }
        for r in await _contacts(ch, org, subjects, scope)
    }
    return judged, contacts


def _sees_platform_admins() -> bool:
    """The configured platform-admin list names operators of the whole deployment, not
    members of this org: a platform admin (or the auth-off operator) reads it."""
    from server.operations.base import Role

    auth = current_auth()
    return auth is None or auth.has_role(Role.PLATFORM_ADMIN)
