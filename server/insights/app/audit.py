"""Audit plane handler — query `loom.audit_log` scoped to the caller — and the
audit trace other domains read (`audit_rows_for_request`)."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator, Sequence
from datetime import datetime
from functools import partial
from typing import Any

from server.auth import authz
from server.auth.fail_closed import note_answered_unverified
from server.code.app.audit_names import listed_namespaces
from server.core import audit_label, request_work
from server.core.ch import get_client, sequential_reads
from server.core.cursors import decode_cursor as _decode_cursor
from server.core.cursors import encode_cursor as _encode_cursor
from server.core.errors import AuthInsufficientError, ValidationError
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app.policy_gate import gate_row
from server.identity.app.restricted_access import administered_namespaces
from server.identity.domain.label_settings_audit import names_an_admin
from server.insights.api.models_audit import AuditListInput, AuditListOutput, AuditListRow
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
from server.memory.app.copy_rule_audit import readable_names
from server.observability.store.erasure_audit import erasure_rows_shown
from server.operations.base import Role
from server.operations.read_projection import project_rows


async def audit_rows_for_request(
    org: str, namespace: str, request_id: str, *, limit: int = 100
) -> list[audit_repo.AuditRow]:
    """The audit events of request `request_id` in `namespace` of `org`, oldest first:
    those of the first `limit` the caller's label scope admits, as `audit.list` lists
    them (`audit_label.served`). The caller names the namespace it already reads: the id
    alone names no tenant."""
    rows = await audit_repo.list_by_request_id(org, namespace, request_id, limit=limit)
    shown = await audit_label.served(org, [r.subject for r in rows])
    return [r for r, kept in zip(rows, shown, strict=True) if kept]


# A page cursor comes in two formats. The previous build reads only the first,
# `<ts>|<request_id>` (everything after the first bar is the id), so this build
# still writes it, and keeps a page from ending inside one write's rows instead
# (`_finish_the_write`). The second, `v2|<ts>|<row_hash>|<request_id>`, adds the row
# hash; no first-format cursor starts with `v` (it starts with the year), and the
# request id goes last so a `|` in it is kept. This build reads both; the next
# release may write v2 (docs/architecture/rolling-upgrades.md, rule 4).
# `record_cursor` writes v2 already: its op is one the previous build does not serve.
_V2 = "v2|"


def record_cursor(row: AuditListRow) -> str:
    """A cursor whose page starts strictly after `row`."""
    raw = f"{_V2}{row.ts.isoformat()}|{row.row_hash}|{row.request_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_page_cursor(cursor: str) -> tuple[datetime, str, str | None]:
    """A page cursor's keyset: (ts, request_id, row_hash), the hash None for a
    first-format cursor."""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except ValueError:
        raise ValidationError("cursor is not one this op issued") from None
    if not raw.startswith(_V2):
        ts, request_id = _decode_cursor(cursor)
        return ts, request_id, None
    try:
        ts_str, row_hash, request_id = raw[len(_V2) :].split("|", 2)
        ts = datetime.fromisoformat(ts_str)
    except ValueError:
        raise ValidationError("cursor is not one this op issued") from None
    # The hash binds as FixedString(64): a SHA-256 hex, or empty for a legacy row.
    if len(row_hash.encode("utf-8")) not in (0, 64):
        raise ValidationError("cursor is not one this op issued")
    return ts, request_id, row_hash


async def namespace_events(
    org: str,
    namespace: str,
    event_type: str,
    *,
    since: datetime | None,
    cursor: str | None,
    limit: int,
    reasons: Sequence[str] = (),
) -> list[AuditListRow]:
    """Up to `limit` of one namespace's `event_type` rows, newest first, after `cursor`
    (one `record_cursor` or `audit.list` issued), with `reasons` only those whose subject
    states one of them. The caller authorizes the namespace."""
    page = await audit_repo.list_page(
        org,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": namespace},
        event_type=event_type,
        since=since,
        before=_decode_page_cursor(cursor) if cursor else None,
        reasons=reasons,
        limit=limit,
    )
    return [AuditListRow(**r.model_dump()) for r in page]


def _same_write(a: audit_repo.AuditRow, b: audit_repo.AuditRow) -> bool:
    return (a.ts, a.request_id) == (b.ts, b.request_id)


# One write's audit rows, read whole: a request writes far fewer.
_WRITE_ROWS = 10_000  # not a setting: a read cap far above one request's rows


async def _finish_the_write(
    page: list[audit_repo.AuditRow], limit: int, read_page: Any
) -> tuple[list[audit_repo.AuditRow], bool]:
    """Cut `page` (up to `limit` + 1 rows) to `limit`. When the cut falls inside
    one write (rows of the same millisecond and request id), the page ends with
    every row of that write, read again whole: their hashes need not differ (a
    legacy row has none), so they cannot be read "after the last hash". The
    cursor names only (ts, request_id), so the next page starts after all of
    them; a page can then hold more than `limit` rows. Returns (rows, has_more)."""
    rows, rest = page[:limit], page[limit:]
    if not (rows and rest and _same_write(rest[0], rows[-1])):
        return rows, bool(rest)
    last = rows[-1]
    write = await read_page(write=(last.ts, last.request_id), limit=_WRITE_ROWS)
    rows = [r for r in rows if not _same_write(r, last)] + write
    older = await read_page(before=(last.ts, last.request_id, None), limit=1)
    return rows, bool(older)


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
    branches, only to one `code.repos` lists them to."""
    shown = await audit_label.served(org, [r.subject for r in page])
    page = [r for r, kept in zip(page, shown, strict=True) if kept]
    events = [(r.event_type, r.subject) for r in page]
    readable = await readable_names(
        org, events, op="audit.list", filed_under=[r.namespace for r in page]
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
    """The pages an `audit.list` that names no namespace answers over [since, until),
    newest first, under `scope` (`org_wide_scope`, resolved once by the caller): each page
    read after the last one's keyset, and never ended inside one write, as the op pages.
    A page reads every row of the window older than its keyset to find its newest
    `limit`, since the table is not sorted by time: a window of n rows costs about
    n**2 / (2 * limit) rows read."""
    where, params = scope
    read_page = partial(
        audit_repo.list_page,
        org,
        scope_where=where,
        scope_params=params,
        since=since,
        until=until,
        limit=limit + 1,  # +1 to detect "more"
        ch=get_client(),
    )
    before: tuple[datetime, str, str | None] | None = None
    while True:
        page = await read_page(before=before)
        page, has_more = await _finish_the_write(page, limit, partial(read_page, before=before))
        yield await _caller_rows(org, page)
        if not has_more:
            return
        before = (page[-1].ts, page[-1].request_id, None)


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


async def handle_audit_list(input: AuditListInput) -> AuditListOutput:
    ontology_term = _term(input)
    _check_mirror_purges(input)
    checked = await _document_check(input)
    # Database counts can reveal a sensitive read filtered out of the page.
    # Decide from the caller's filters before reading any rows.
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
    read_page = partial(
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
        limit=input.limit + 1,  # +1 to detect "more"
        ch=ch,
    )
    before = _decode_page_cursor(input.cursor) if input.cursor else None
    page = await read_page(before=before)
    # The page's last write is read again under the same cursor.
    page, has_more = await _finish_the_write(page, input.limit, partial(read_page, before=before))
    # Decided before the field projection, so a call that asks for `subject` alone gets the
    # same.
    rows = await _caller_rows(input.org, page)
    if input.namespace and held:
        _under_namespace(rows, held, input.namespace)
    # Paged by the rows read: a page whose rows the caller is served none of still has a
    # next one.
    next_cursor = _encode_cursor(page[-1].ts, page[-1].request_id) if page and has_more else None
    # A page that may hold a mirror's rows says which they are whatever the projection.
    always = frozenset({"ts", "mirror"} if input.mirror_purges else {"ts"})
    project_rows(rows, AuditListRow, input.fields, always=always)
    return AuditListOutput(rows=rows, next_cursor=next_cursor, **matched)
