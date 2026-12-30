"""Audit plane handler — query `loom.audit_log` scoped to the caller — and the
audit trace other domains read (`audit_rows_for_request`)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from datetime import datetime
from functools import partial
from typing import Any

from server.auth import authz
from server.auth.fail_closed import note_answered_unverified
from server.code.app.audit_names import listed_namespaces
from server.core import audit_label, request_work
from server.core.ch import get_client, op_named, sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError, ValidationError
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app.policy_gate import gate_row
from server.identity.app.restricted_access import administered_namespaces, note_named_namespace
from server.identity.domain.label_settings_audit import names_an_admin
from server.insights.api.models_audit import AuditListInput, AuditListOutput, AuditListRow
from server.insights.app import audit_pages
from server.insights.store import audit as audit_repo
from server.knowledge.app import mirrors, sources
from server.knowledge.app.removal_audit import (
    PURGED,
    address_hmac,
    address_sha256,
    keyed_of_earlier,
)
from server.knowledge.domain.source_links import document_addresses, is_slack_message_link
from server.knowledge.domain.sources import normalize_name
from server.memory.app.copy_rule_audit import audit_names, readable_names
from server.observability.store.erasure_audit import erasure_rows_shown
from server.operations.base import Role
from server.operations.read_projection import project_rows
from server.operations.reply_shape import ReplyResume


async def audit_rows_for_request(
    org: str, namespace: str, request_id: str, *, limit: int = 100
) -> list[audit_repo.AuditRow]:
    """The audit events of request `request_id` in `namespace` of `org`, oldest first: the
    first `limit` the caller's label scope admits (`audit_label.served`), as `audit.list`
    lists them. The read takes every row of the request up to `WRITE_ROWS` before the
    labels leave any out, so how many it answers tells nothing of those, and the read and
    the label filter run as a page's do (`audit_pages.decided`). The caller names the
    namespace it already reads: the id alone names no tenant."""

    async def decide() -> list[audit_repo.AuditRow]:
        rows = await audit_repo.list_by_request_id(
            org, namespace, request_id, limit=audit_pages.WRITE_ROWS
        )
        return (await audit_pages.served(org, rows))[:limit]

    rows = await audit_pages.decided(decide())
    await audit_label.answered(org, (r.subject for r in rows))
    return rows


async def namespace_events(
    org: str,
    namespace: str,
    event_type: str,
    *,
    since: datetime | None,
    limit: int,
    reasons: Sequence[str] = (),
) -> list[AuditListRow]:
    """Up to `limit` of one namespace's `event_type` rows, newest first, with `reasons`
    only those whose subject states one of them, as stored: a worker's read, which serves
    no caller. The caller authorizes the namespace."""
    page = await audit_repo.list_page(
        org,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": namespace},
        event_type=event_type,
        since=since,
        reasons=reasons,
        limit=limit,
    )
    return [AuditListRow(**r.model_dump()) for r in page]


async def served_events(
    org: str,
    namespace: str,
    event_type: str,
    *,
    since: datetime | None,
    after: audit_pages.Position | None,
    size: int,
    keep: audit_pages.Keep,
    cut: audit_pages.Cut,
) -> tuple[list[AuditListRow], audit_pages.Position | None]:
    """A page of one namespace's `event_type` rows, newest first, after `after`: the page
    `cut` makes of the rows the caller's label scope admits and `keep` keeps, read on past
    the rows left out (`audit_pages.filled`), and where the next page starts. The caller
    authorizes the namespace and seals the position it answers."""
    read = partial(
        audit_repo.list_page,
        org,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": namespace},
        event_type=event_type,
        since=since,
    )

    async def kept(rows: list[audit_repo.AuditRow]) -> list[audit_repo.AuditRow]:
        return await keep(await audit_pages.served(org, rows))

    page, nxt = await audit_pages.filled(org, read, kept, cut, after, size=size)
    return [AuditListRow(**r.model_dump()) for r in page], nxt


async def namespace_tail(org: str, namespace: str, n: int, *, ch: Any) -> list[audit_repo.AuditRow]:
    """The newest `n` rows of `namespace` the caller's label scope admits, newest first,
    read on past the rows it leaves out (`audit_pages.filled`): fewer only when the
    namespace holds fewer or the read reached its bound, so how many it answers tells
    nothing of those left out."""
    read = partial(
        audit_repo.list_page,
        org,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": namespace},
        ch=ch,
    )

    def first(rows: list[audit_repo.AuditRow]) -> tuple[list[audit_repo.AuditRow], bool]:
        return rows[:n], len(rows) > n

    page, _ = await audit_pages.filled(
        org, read, partial(audit_pages.served, org), first, None, size=n
    )
    return page


# The documents one day's deletion check reads: a recording source holds a few dozen
# meetings a day at most.
# not a setting: CheckDocument.tsx and cli_audit.py hold the same cap to say a check reached it
MAX_DAY_DOCUMENTS = 100


async def _require_admin(org: str, namespace: str | None, field: str, refusal: str) -> str:
    """The namespace a document check names, once the caller is its admin: one check per
    call, never per row."""
    if not namespace:
        raise ValidationError(f"{field}: name the namespace the document lives in")
    reach = await authz.row_reach(org, namespace, Role.ADMIN)
    if reach is None:  # an admin check that could not be read: the server's refusal
        note_answered_unverified()
    if not reach:
        raise AuthInsufficientError(refusal)
    return namespace


async def _document_check(input: AuditListInput) -> str | None:
    """The namespace a document check names, once its fields are valid and the caller is
    that namespace's admin; None when the call sends no document field. Reads no store:
    `_document_match` does, once the namespace's history rules were asked. A blank value
    is refused: read as no filter, it would answer every row as the check."""
    by_day = input.document_source is not None or input.document_day is not None
    if input.document is not None:
        if not input.document.strip():
            raise ValidationError("document: give the document's address or a link to it")
        if by_day:
            raise ValidationError("document: send it alone, or document_source with document_day")
        return await _require_admin(
            input.org,
            input.namespace,
            "document",
            "Checking a document's deletion record needs a namespace admin.",
        )
    if not by_day:
        return None
    if input.document_source is None or input.document_day is None:
        raise ValidationError("document_source and document_day: send both")
    if not normalize_name(input.document_source):
        raise ValidationError("document_source: give the source's name")
    return await _require_admin(
        input.org,
        input.namespace,
        "document_source",
        "Checking a source's deletions needs a namespace admin.",
    )


async def _document_match(
    input: AuditListInput, ns: str, mirrors_read: Sequence[str]
) -> audit_repo.DocumentMatch:
    """What the document check of namespace `ns` matches rows on, for a call
    `_document_check` admitted. `document` takes every address the value may name a
    stored document by, with its keyed hash in `ns` and in each of `mirrors_read`, the
    mirrors whose purge rows the page reads (`address_hmac` binds the namespace a row is
    filed under), and its sha256, which rows of an earlier build hold; `document_source`
    with `document_day` the hashes of that source's documents the day's `.removed` and
    `.deferred` rows name, all empty when there are none, with the keyed hash of each
    document such a row of an earlier build names by its sha256 while its removal record
    holds the address: its later rows this build wrote name it so (a purge, a released
    hold's delete)."""
    if input.document is not None:
        slack = is_slack_message_link(input.document)
        teams = await sources.slack_team_ids(input.org, ns) if slack else ()
        addresses = document_addresses(input.document, slack_team_ids=teams)
        keyed = [address_hmac(input.org, n, a) for n in (ns, *mirrors_read) for a in addresses]
        return audit_repo.DocumentMatch(keyed, [address_sha256(a) for a in addresses], addresses)
    assert input.document_source is not None and input.document_day is not None
    # Stored lower-case, as every source op reads the name it is given.
    source = normalize_name(input.document_source)
    day = await audit_repo.removed_on_day(
        input.org, ns, source, input.document_day, limit=MAX_DAY_DOCUMENTS
    )
    pairs = await keyed_of_earlier(input.org, ns, day.sha256s)
    return audit_repo.DocumentMatch(
        sorted({*day.hmacs, *pairs}), day.sha256s, [], tuple(sorted(pairs.items()))
    )


def _matched(input: AuditListInput, document: audit_repo.DocumentMatch) -> dict[str, Any]:
    """The output fields that say what a document check matched rows on; a day's check
    also pairs each keyed hash with the sha256 of the same document."""
    matched: dict[str, Any] = {
        "document_hmacs": document.hmacs,
        "document_sha256s": document.sha256s,
    }
    if input.document is None:
        matched["document_sha256_of"] = dict(document.same)
    return matched


async def org_wide_scope(org: str) -> tuple[str, dict[str, Any]] | None:
    """The predicate and its parameters of an `audit.list` that names no namespace: the
    rows of every namespace the caller reads; None when it reads none of the org."""
    from server.auth.context import readable_collections, resolve_org_scope

    scope = await resolve_org_scope(org)
    if not scope.accessible:
        return None
    where, params = scope.where, dict(scope.params)
    if scope.names is None:
        # An erasure that spans namespaces files its rows under `-`, which a scope of the
        # whole org admits; a member's lists namespaces only.
        term, bound = erasure_rows_shown(org, scope.hidden, await readable_collections(org))
        where += term
        params.update(bound)
    return where, params


async def _caller_rows(org: str, page: list[audit_repo.AuditRow]) -> list[AuditListRow]:
    """`page` as `audit.list` answers the caller: a row that names a labelled row only
    when the caller's label scope admits its label (`audit_label.served`), a copy's source
    name, and a copy rule run's source counts, only to a caller who reads that source, the
    namespaces of a changed default label, the namespace at the other end of a document
    move, the namespaces a declassification dropped, the namespace a restored snapshot
    was taken from and the namespace of a forked procedure's original only to one who
    reads them, the namespaces an account's, a token's or a consent's row lists as held
    only as the caller's read of the whole org shows them, beside the namespace the row
    is filed under, and a repository group edit's members, or a trunk access change's
    branches, only to one `code.repos` lists them to.

    A page of `org_wide_pages` holds the rows of `limit` rows read, so which served rows
    share one depends on the rows left out: the label filter runs as a page's does
    (`audit_pages.decided`), and the answer as private work (`audit_pages.unseen`), whose
    checks leave no restricted-access row (`notes=False`), which `org_wide_pages` leaves
    once for each namespace its pages name (`_note_named`). The answer's checks, of served
    rows alone, keep their platform-access rows and handler checks. A check that could not
    be made still marks the request."""
    served = await audit_pages.decided(audit_pages.served(org, page))
    await audit_label.answered(org, (r.subject for r in served))
    return await audit_pages.unseen(_answered(org, served, notes=False))


async def _note_named(org: str, rows: list[AuditListRow], noted: set[str]) -> None:
    """Leave the restricted-access row of each namespace the answered `rows` name
    (`audit_names`) that is not in `noted`, the namespaces earlier pages of the read named
    (`note_named_namespace`), counted: at most one row a namespace, however the served rows
    fall into pages. An answer names only the namespaces its viewer checks admitted
    (`_answered`) and the one a row is filed under, which the caller reads it as a reader
    of, so no check is made again."""
    named = sorted({n for r in rows for n in audit_names(r.event_type, r.subject, org)} - noted)
    noted.update(named)
    for namespace in named:
        await note_named_namespace(org, namespace, op="audit.list", transport="op")


async def _answered(
    org: str, page: list[audit_repo.AuditRow], *, notes: bool = True
) -> list[AuditListRow]:
    """The rows of `page`, each one the caller is served, as `_caller_rows` answers them;
    with `notes` false the checks of the names they hold leave no restricted-access row
    (`readable_names`)."""
    events = [(r.event_type, r.subject) for r in page]
    readable = await readable_names(
        org, events, op="audit.list", filed_under=[r.namespace for r in page], notes=notes
    )
    listed = await listed_namespaces(org, events)
    # The admins a label settings change names, only to an admin of the row's namespace.
    admin_of = await administered_namespaces(
        org, (r.namespace for r in page if names_an_admin(r.event_type, r.subject))
    )
    rows = [
        AuditListRow(
            **{
                **r.model_dump(),
                "subject": caller_audit_subject(
                    r.event_type,
                    r.subject,
                    org=org,
                    # The row's own namespace is one its reader reads (`held_names_shown`).
                    readable_names=readable | {r.namespace},
                    listed_namespaces=listed,
                    names_admins=r.namespace in admin_of,
                ),
            }
        )
        for r in page
    ]
    # `row_hash` covers the stored subject, so a row whose subject leaves a name, a count
    # or an error's text out answers none. The labels alone (`audit_label.without_labels`)
    # name what the row's reader holds, and a row answered without them keeps its hash.
    for stored, row in zip(page, rows, strict=True):
        if row.subject != audit_label.without_labels(stored.subject):
            row.row_hash = ""
    return rows


async def org_wide_pages(
    org: str,
    scope: tuple[str, dict[str, Any]],
    *,
    since: datetime,
    until: datetime,
    limit: int,
) -> AsyncGenerator[list[AuditListRow], None]:
    """The rows an `audit.list` that names no namespace answers over [since, until),
    newest first, under `scope` (`org_wide_scope`, resolved once by the caller), in pages of
    `limit` rows read: each page read after the last one's keyset and never ended inside
    one write (`audit_pages.whole_writes`), then cut to the rows the caller is served
    (`_caller_rows`). The reads and the answers run as private work, as a page's do
    (`audit_pages.filled`), and each namespace the answered rows name leaves its
    restricted-access row once, before the first page that names it goes out
    (`_note_named`): neither the work counted nor those rows depend on the rows left out.
    A page reads every row of the window older than its keyset to find its newest `limit`,
    since the table is not sorted by time: a window of n rows costs about
    n**2 / (2 * limit) rows read."""
    where, params = scope
    read = partial(
        audit_repo.list_page,
        org,
        scope_where=where,
        scope_params=params,
        since=since,
        until=until,
        ch=get_client(),
    )
    before: audit_pages.Position | None = None
    noted: set[str] = set()
    while True:
        with private_work(), op_named():
            page, has_more = await audit_pages.whole_writes(read, before, limit)
        rows = await _caller_rows(org, page)
        await _note_named(org, rows, noted)
        yield rows
        if not has_more:
            return
        before = audit_pages.position(page[-1])


def _term(input: AuditListInput) -> tuple[str, str | None] | None:
    """The (kind, name or None) of the term whose history the call reads; None for no
    term. A name alone is refused: an entity type and a relation can share it. A term
    beside a document field is refused too: no row is about both, and the empty page
    would read as a document with no deletion record."""
    if input.term_kind is None:
        if input.term_name is not None:
            raise ValidationError(
                "audit.list: send term_kind with term_name; an entity type and a relation "
                "can share a name",
                reason="term_kind_missing",
                field="term_name",
            )
        return None
    if (input.document, input.document_source, input.document_day) != (None, None, None):
        raise ValidationError(
            "audit.list: send term_kind without document, document_source and document_day; "
            "no row is about both a term and a document",
            reason="term_beside_document",
            field="term_kind",
        )
    return input.term_kind, input.term_name


def _check_mirror_purges(input: AuditListInput) -> None:
    """Refuse `mirror_purges` before any read unless the call names a namespace and comes
    from a platform admin, with auth on: a mirror's counts and the documents purged there
    are a platform admin's alone (docs/architecture/document-sources.md, Threat model). The
    refusal is the same for every namespace, so it tells nothing of the one named."""
    if not input.mirror_purges:
        return
    if not input.namespace:
        raise ValidationError(
            "audit.list: mirror_purges reads the mirrors of one namespace; name it",
            reason="mirror_purges_without_namespace",
            field="mirror_purges",
        )
    authz.require_platform_admin(
        "Reading the purges in a namespace's mirrors needs a platform admin."
    )


async def _mirrors_of(org: str, namespace: str) -> list[str]:
    """Every mirror `namespace` has had, a forgotten one included, read from every replica's
    writes: a purge in one stays in the audit trail after the mirror is forgotten."""
    with sequential_reads():
        return list(await mirrors.mirrors_of(org, [namespace]))


def _under_namespace(rows: list[AuditListRow], held: list[str], namespace: str) -> None:
    """Each row of a mirror in `held` answered under `namespace`, the namespace it mirrors,
    marked `mirror`: no answer names a mirror."""
    for row in rows:
        if row.namespace in held:
            row.namespace, row.mirror = namespace, True


# The input fields that decide no row, which a page cursor is not bound to: the page's size
# and position, the projection and the reply's shape (`ReplyResume`).
_NOT_FILTERS = frozenset({"org", "limit", "cursor", "fields", *ReplyResume.model_fields})


def list_scope(input: AuditListInput) -> list[str]:
    """What the cursor of an `audit.list` page is bound to (`audit_pages.scope`): the
    caller and every argument that decides the rows, so it pages no other listing."""
    filters = input.model_dump(mode="json", exclude=set(_NOT_FILTERS))
    return audit_pages.scope("audit.list", input.org, filters)


async def handle_audit_list(input: AuditListInput) -> AuditListOutput:
    ontology_term = _term(input)
    _check_mirror_purges(input)
    checked = await _document_check(input)
    # Rows left out count in no part (private work); this keeps the header alike whether or
    # not the page serves a sensitive read. Decided from the filters before any row is read.
    if (
        input.event_type in (None, "memory.sensitive_read")
        and input.resolver_memory_ids is None
        and checked is None
        and ontology_term is None
    ):
        request_work.withhold_store_parts()
    ch = get_client()
    scope_where = ""
    params: dict[str, Any] = {}
    held: list[str] = []
    if input.namespace:
        # The op sets skip_namespace_authz so the org-wide read reaches the
        # handler; a named namespace takes the gate here, as a read of it would
        # (restricted, collections, delegated tokens), and an empty page when it
        # refuses, so the answer confirms nothing. The check notes the namespace it
        # admits the caller on, and the transport writes its restricted-access audit row
        # once the handler has answered (`gates.handled`).
        from server.auth.authz import row_in_scope

        if not await row_in_scope(input.org, input.namespace, files_row=True):
            return AuditListOutput(rows=[], next_cursor=None)
        await gate_row("audit.list")
        params["ns"] = input.namespace
        # The org layer's vocabulary rows beside the namespace's own: the namespace
        # inherits the org's terms, so their history is part of its own.
        inherited = ""
        if input.namespace != "-":
            inherited = audit_repo.ORG_ONTOLOGY_MATCH
            params["org_ontology_events"] = list(audit_repo.ORG_ONTOLOGY_EVENTS)
        scope_where = f" AND (namespace = {{ns:String}}{inherited})"
        if input.mirror_purges:
            held = await _mirrors_of(input.org, input.namespace)
        if held:
            # The mirrors' purge rows beside the namespace's own, in the sort key's ranges
            # of (org, mirror, event_type).
            scope_where = (
                " AND (namespace = {ns:String} OR (namespace IN {mirrors:Array(String)}"
                f" AND event_type = {{mirror_event:String}}){inherited})"
            )
            params.update(mirrors=held, mirror_event=PURGED)
        if input.namespace == "-":
            # The org's own rows, and the erasures that span namespaces (`erasure_rows_shown`)
            # but those naming a namespace an org-wide read leaves out, as the org scope below.
            from server.auth.context import org_wide_read_hidden, readable_collections

            term, bound = erasure_rows_shown(
                input.org,
                await org_wide_read_hidden(input.org),
                await readable_collections(input.org),
            )
            scope_where += term
            params.update(bound)
    else:
        org_wide = await org_wide_scope(input.org)
        if org_wide is None:
            return AuditListOutput(rows=[], next_cursor=None)
        scope_where, bound = org_wide
        params.update(bound)
    # Read after the scope gate: a call a history rule refuses reads no store.
    document = await _document_match(input, checked, held) if checked is not None else None
    matched: dict[str, Any] = {}
    if document is not None:
        matched = _matched(input, document)
        if document.empty():
            # No document the day names; after the scope gate, which notes the read.
            return AuditListOutput(rows=[], next_cursor=None, **matched)
    read = partial(
        audit_repo.list_page,
        input.org,
        scope_where=scope_where,
        scope_params=params,
        event_type=input.event_type,
        actors=input.actor,
        resolver_memory_ids=input.resolver_memory_ids,
        since=input.since,
        until=input.until,
        document=document,
        term=ontology_term,
        ch=ch,
    )
    listing = list_scope(input)
    before = audit_pages.opened(listing, input.cursor) if input.cursor else None
    # Filled past the rows the caller is not served, so neither the page nor its cursor
    # tells of them.
    page, after = await audit_pages.filled(
        input.org,
        read,
        partial(audit_pages.served, input.org),
        audit_pages.first_writes(input.limit),
        before,
        size=input.limit,
    )
    # Decided before the field projection, so a call that asks for `subject` alone gets the
    # same.
    rows = await _answered(input.org, page)
    if input.namespace and held:
        _under_namespace(rows, held, input.namespace)
    next_cursor = audit_pages.seal(listing, after) if after is not None else None
    # A page that may hold a mirror's rows says which they are whatever the projection.
    always = frozenset({"ts", "mirror"} if input.mirror_purges else {"ts"})
    project_rows(rows, AuditListRow, input.fields, always=always)
    return AuditListOutput(rows=rows, next_cursor=next_cursor, **matched)
