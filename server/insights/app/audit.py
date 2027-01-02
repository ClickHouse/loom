"""Audit plane handler — query `loom.audit_log` scoped to the caller — and the
audit trace other domains read (`audit_rows_for_request`)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from datetime import datetime
from functools import partial
from typing import Any

from server.auth import authz
from server.auth.context import reads_every_copy
from server.auth.fail_closed import note_answered_unverified
from server.code.app.audit_names import listed_namespaces
from server.core import audit_label, request_work
from server.core.ch import get_client, op_named, sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError, ValidationError
from server.erasure.domain.failure_reason import (
    LABELS_NAMED_EVENTS,
    caller_audit_subject,
    label_counted,
)
from server.identity.app.policy_gate import gate_row
from server.identity.app.restricted_access import administered_namespaces, note_named_namespace
from server.identity.domain.label_settings_audit import names_an_admin
from server.insights.api.models_audit import (
    AuditListInput,
    AuditListOutput,
    AuditListRow,
    AuditMirrorPurgesInput,
)
from server.insights.app import audit_pages
from server.insights.store import audit as audit_repo
from server.knowledge.app import mirrors, served_counts, sources
from server.knowledge.app.removal_audit import PURGED, address_sha256, sha256_hmac
from server.knowledge.domain.removals import DELETE_EVENT
from server.knowledge.domain.served_counts import NO_COUNTS, AuditCounts
from server.knowledge.domain.source_links import (
    document_addresses,
    is_slack_message_link,
    link_kind,
    web_link,
)
from server.knowledge.domain.sources import (
    json_object,
    mirror_source_id,
    mirror_uri,
    mirror_uri_suffix,
    normalize_name,
)
from server.memory.app.copy_rule_audit import audit_names, counted_sources, readable_names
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
    await audit_pages.answered(org, map(audit_pages.judged, rows))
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
    nothing of those left out. Its rows of one document only where the scope leaves no row
    of the namespace out, decided before any row is read (`audit_label.whole_namespaces`)
    from a scope taken unnoted: the page notes it with the rows it serves
    (`audit_pages.answered`)."""
    whole = await audit_label.whole_namespaces(org, [namespace], noted=False)
    read = partial(
        audit_repo.list_page,
        org,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": namespace},
        per_document=namespace in whole,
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
# The source ids one mirror check reads to hash a value's stored forms with: the namespace's
# sources of the link's kind, worker sources left out, or every source for a value of no
# source kind's link form; active and retired. More is refused.
# not a setting: bounds the keyed hashes one check computes and sends
MAX_MIRROR_SOURCES = 1000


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


async def _addresses_of(org: str, namespace: str, value: str) -> list[str]:
    """Every address `value` may name a stored document of `namespace` by
    (`document_addresses`), a Slack link's in each workspace the namespace's sources read."""
    slack = is_slack_message_link(value)
    teams = await sources.slack_team_ids(org, namespace) if slack else ()
    return document_addresses(value, slack_team_ids=teams)


def _match_of(
    org: str, stored: Sequence[str], keyed_in: Sequence[str], addresses: list[str]
) -> audit_repo.DocumentMatch:
    """The rows naming one of the `stored` addresses: by its keyed hash in each namespace of
    `keyed_in` (a row binds the namespace it is filed under) and by its sha256, which rows
    of an earlier build hold, each keyed hash paired with its sha256; and by one of
    `addresses` itself."""
    sha256s = list(dict.fromkeys(address_sha256(a) for a in stored))
    pairs = {sha256_hmac(org, n, h): h for n in keyed_in for h in sha256s}
    return audit_repo.DocumentMatch(list(pairs), sha256s, addresses, pairs)


async def _mirror_match(
    org: str, namespace: str, value: str, mirrors_held: Sequence[str]
) -> audit_repo.DocumentMatch:
    """The purge rows of `mirrors_held` about the document `value` names. A mirror stores a
    copy at `mirror_uri(address, source_id)`. A value that ends in a source's id (a `#` and
    a lower-case dashed UUID) is such an address: each address it may name is taken with
    that id alone, and no registry is read. Any other value's addresses are taken with the
    id of each source of the namespace of the link's kind, no worker source among them, or,
    for a value of no source kind's link form (an address, or a link on another host), with
    the id of every source; active or retired, whatever its access now: a purge can follow a
    retirement or an access change. A worker source stores its copies at addresses the
    server builds (`assigned_source.copy_uri`), never at a link's, so no link finds its
    copy; its stored address does, with its suffix by that id alone, and without it as a
    value of no source kind's link form, which takes every source. Its cost: one registry
    statement, and the hashes of (addresses x (ids + 1)) forms, keyed in each mirror; past
    MAX_MIRROR_SOURCES ids the check is refused rather than answered in part, and the stored
    address still answers."""
    given = mirror_source_id(value)
    # A stored address is read as the address before its source's id, with that id alone.
    bare = value.strip().removesuffix(mirror_uri_suffix(given)) if given else value
    forms = await _addresses_of(org, namespace, bare)
    ids = [given]
    if not given:
        kind = link_kind(web_link(value))
        ids = await sources.registered_source_ids(
            org, namespace, kind, limit=MAX_MIRROR_SOURCES + 1
        )
    if len(ids) > MAX_MIRROR_SOURCES:
        raise ValidationError(
            f"document: this namespace has had more than {MAX_MIRROR_SOURCES} sources that"
            " may hold a copy of it, more than one check reads; give the address the mirror"
            " stores, `<address>#<source id>`"
        )
    stored = [*forms, *(mirror_uri(a, sid) for sid in ids for a in forms)]
    return _match_of(org, stored, mirrors_held, [])


async def _document_match(
    input: AuditListInput, ns: str, per_document: bool
) -> audit_repo.DocumentMatch:
    """What the document check of namespace `ns`, admitted by `_document_check`, matches
    rows on. `document` takes each address the value may name (`_addresses_of`). A day
    takes the hashes its `.removed` and `.deferred` rows name, MAX_DAY_DOCUMENTS
    documents at most, with the keyed hash this computes from each sha256 among them
    (`sha256_hmac`), paired with it; none, reading no row, for a caller not served the
    namespace's rows of one document (not `per_document`), since those rows may name a
    copy its label scope leaves out. The answer names the day's hashes, so where it found
    some the scope that decided `per_document` is noted for it
    (`audit_label.whole_namespaces`)."""
    if input.document is not None:
        addresses = await _addresses_of(input.org, ns, input.document)
        return _match_of(input.org, addresses, (ns,), addresses)
    assert input.document_source is not None and input.document_day is not None
    if not per_document:
        return audit_repo.DocumentMatch([], [], [], {})
    # Stored lower-case, as every source op reads the name it is given.
    source = normalize_name(input.document_source)
    # A document's rows name it in two forms at most, so twice the cap in hashes holds the
    # cap in documents whenever the day has that many.
    hmacs, sha256s = await audit_repo.removed_on_day(
        input.org, ns, source, input.document_day, limit=2 * MAX_DAY_DOCUMENTS
    )
    pairs = {sha256_hmac(input.org, ns, h): h for h in sha256s}
    # The day's documents in the read's order, an earlier build's by sha256 and then this
    # build's alone by keyed hash: the cap keeps their first ones, which the read holds
    # whole whatever its limit cut, since it reads every sha256 before any keyed hash.
    ordered = [*pairs, *(k for k in hmacs if k not in pairs)]
    kept = ordered[:MAX_DAY_DOCUMENTS]
    sha256_of = {k: pairs[k] for k in kept if k in pairs}
    if kept:
        await audit_label.whole_namespaces(input.org, [ns])
    return audit_repo.DocumentMatch(sorted(kept), sorted(sha256_of.values()), [], sha256_of)


async def _listed_shown(org: str, checked: str | None) -> AuditCounts:
    """Which `knowledge.delete` rows that name their addresses in a list a document check
    of namespace `checked` matches, as `caller_audit_subject` answers such a row whole
    (`served_counts.listed_served`): the counts the caller is served over the namespace's
    documents and the lapsed removal entries of it the caller holds
    (`served_counts.audit_counts_shown`). The row of a retirement page or of a released
    hold's delete may count and name a document the caller is not served, a copy stored
    under a removal entry the caller does not hold. Decided from the label state alone,
    never from a row; every row, reading none, without a document check."""
    if checked is None:
        return AuditCounts(documents=True, erasures=True, labels=None)
    shown = await served_counts.audit_counts_shown(
        org, [checked], op="audit.list", labels_for=[checked]
    )
    return shown.get(checked, NO_COUNTS)


def _admits_deletes(input: AuditListInput) -> bool:
    """Whether the filters of `input` admit a `knowledge.delete` row: no other event type
    and no memory ids, which a delete row names none of."""
    return input.event_type in (None, DELETE_EVENT) and input.resolver_memory_ids is None


def _matched(document: audit_repo.DocumentMatch) -> dict[str, Any]:
    """The output fields that say what a document check matched rows on, with each keyed
    hash's sha256, so a client pairs a document's rows of the two forms."""
    return {
        "document_hmacs": document.hmacs,
        "document_sha256s": document.sha256s,
        "document_sha256_of": dict(document.sha256_of),
    }


def _matched_on(
    document: audit_repo.DocumentMatch, page: Sequence[audit_repo.AuditRow]
) -> dict[str, Any]:
    """`_matched` cut to the hashes `page`'s purge rows hold: a mirror check's candidates
    run to forms x sources x mirrors, too many to answer on every page, and their count
    would tell how many sources and mirrors the namespace has had."""
    keyed: set[str] = set()
    earlier: set[str] = set()
    sha256s = set(document.sha256s)
    for row in page:
        subject = json_object(row.subject)
        if (k := subject.get("address_hmac")) in document.sha256_of:
            keyed.add(k)
        if (h := subject.get("address_sha256")) in sha256s:
            earlier.add(h)
    sha256_of = {k: document.sha256_of[k] for k in sorted(keyed)}
    return _matched(
        audit_repo.DocumentMatch(
            sorted(keyed), sorted(earlier | set(sha256_of.values())), [], sha256_of
        )
    )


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
    """`page` as `audit.list` answers the caller: a row that names a labelled row only when
    the caller's label scope admits its label (`audit_label.served`), a row of one document
    only where that scope leaves no row of its namespace out (`audit_label.whole_namespaces`),
    a copy's source name only to a caller who reads that source, a copy rule run's source
    name and counts only to one who also holds every removal entry of it, a legal hold op's,
    a source removal's, a retention change's and an exclusion rule's counts, a source
    exclusion's `retired`, and the count and address hashes of a retirement page's or a
    released hold's `knowledge.delete` row, only where the caller's labels hide no row they
    count (`served_counts.audit_counts_shown`) and, of a row that names the lapsed removal
    entries of its namespace when it was written, where the caller holds every one, the
    namespaces of a changed default label, the namespace at the other end of a document
    move, the namespaces a declassification dropped, the namespace a restored snapshot was
    taken from and the namespace of a forked procedure's original only to one who reads
    them, the namespaces an account's, a token's or a consent's row lists as held only as
    the caller's read of the whole org shows them, beside the namespace the row is filed
    under, and a repository group edit's members, or a trunk access change's branches, only
    to one `code.repos` lists them to.

    A page of `org_wide_pages` holds the rows of `limit` rows read, so which served rows
    share one depends on the rows left out: the label filter runs as a page's does
    (`audit_pages.decided`), and the answer as private work (`audit_pages.unseen`), whose
    checks leave no restricted-access row (`notes=False`), which `org_wide_pages` leaves
    once for each namespace its pages name (`_note_named`). The answer's checks, of served
    rows alone, keep their platform-access rows and handler checks. A check that could not
    be made still marks the request."""
    served = await audit_pages.decided(audit_pages.served(org, page))
    await audit_pages.answered(org, map(audit_pages.judged, served))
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
    counted = await counted_sources(org, events, readable, op="audit.list")
    # An erasure's or a source purge's counts go only to a request that reads every copy.
    reads_counts = reads_every_copy()
    # A hold op's, a source op's and a listed delete's counts, by the caller's label scope
    # of the namespace the row is filed under.
    judged = [r for r in page if label_counted(r.event_type, r.subject)]
    holds = await served_counts.audit_counts_shown(
        org,
        (r.namespace for r in judged),
        op="audit.list",
        labels_for={r.namespace for r in judged if r.event_type in LABELS_NAMED_EVENTS},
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
                    counted_sources=counted,
                    reads_counts=reads_counts,
                    hold_counts=holds.get(r.namespace, NO_COUNTS),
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


def list_scope(input: AuditListInput | AuditMirrorPurgesInput, op: str) -> list[str]:
    """What the cursor of a page of `op` is bound to (`audit_pages.scope`): the caller and
    every argument that decides the rows, so it pages no other listing."""
    filters = input.model_dump(mode="json", exclude=set(_NOT_FILTERS))
    return audit_pages.scope(op, input.org, filters)


def _withheld(
    per_document: bool,
    input: AuditListInput,
    term: tuple[str, str | None] | None,
    events: Sequence[str] = audit_label.PER_DOCUMENT_EVENTS,
) -> bool | None:
    """`documents_withheld` of an `audit.list` of one namespace that read its rows of one
    document (`per_document`) or left them out, the rows of `events` then left out: true
    when it left them out and its filters admit such a row, null otherwise. Decided from
    the input and the scope alone: an `event_type` of another event, `resolver_memory_ids`
    or a vocabulary `term` admit none, so nothing was left out, and neither does `-`, the
    org's own rows, under which no writer files a row of one document (each files it under
    the document's namespace); its statement still leaves them out. A day check that read
    no hash for such a caller leaves out every row it matches, HASH_NAMED_EVENTS: a move, a
    restore or a person's delete names its document by `source_uri` alone, which no day
    check matches."""
    admitted = (
        input.namespace != "-"
        and (input.event_type is None or input.event_type in events)
        and input.resolver_memory_ids is None
        and term is None
    )
    return True if admitted and not per_document else None


async def handle_audit_list(input: AuditListInput) -> AuditListOutput:
    ontology_term = _term(input)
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
    per_document = True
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
        # Its rows of one document only to a caller whose label scope leaves no row of it
        # out, decided before any row is read; the answer says when they are left out, so a
        # check does not read their absence as no deletion. An org-wide read cuts them row
        # by row (`audit_pages.served`) and says nothing: a mark there would come from the
        # rows read, and tell that a namespace the caller is cut from holds such rows.
        # The scope is taken unnoted: the page notes it with the rows it serves.
        whole = await audit_label.whole_namespaces(input.org, [input.namespace], noted=False)
        per_document = input.namespace in whole
        params["ns"] = input.namespace
        # The org layer's vocabulary rows beside the namespace's own: the namespace
        # inherits the org's terms, so their history is part of its own.
        inherited = ""
        if input.namespace != "-":
            inherited = audit_repo.ORG_ONTOLOGY_MATCH
            params["org_ontology_events"] = list(audit_repo.ORG_ONTOLOGY_EVENTS)
        scope_where = f" AND (namespace = {{ns:String}}{inherited})"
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
    document = None
    if checked is not None:
        document = await _document_match(input, checked, per_document)
    matched: dict[str, Any] = {}
    if document is not None:
        matched = _matched(document)
        if document.empty():
            # No document the day names, or none read for a caller not served the rows of
            # one document, when every row the check matches was left out; after the scope
            # gate, which notes the read.
            withheld = _withheld(per_document, input, ontology_term, audit_repo.HASH_NAMED_EVENTS)
            return AuditListOutput(
                rows=[], next_cursor=None, **matched, documents_withheld=withheld
            )
    listed = await _listed_shown(input.org, checked)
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
        # The entries held judge the listed rows only where `listed_deletes` keeps them.
        listed_deletes=listed.documents,
        listed_held=listed.labels,
        term=ontology_term,
        per_document=per_document,
        ch=ch,
    )
    # Said where the listed deletes or the rows of one document were left out and the
    # filters admit one, so no client reads the rows left as the whole record of the document.
    if (not listed.documents and _admits_deletes(input)) or _withheld(
        per_document, input, ontology_term
    ):
        matched["documents_withheld"] = True
    listing = list_scope(input, "audit.list")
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
    next_cursor = audit_pages.seal(listing, after) if after is not None else None
    project_rows(rows, AuditListRow, input.fields, always=frozenset({"ts"}))
    return AuditListOutput(rows=rows, next_cursor=next_cursor, **matched)


async def handle_audit_mirror_purges(input: AuditMirrorPurgesInput) -> AuditListOutput:
    """The `knowledge.document.purged` rows of every mirror `input.namespace` has had, each
    under the namespace with `mirror: true`: a platform admin's alone, with auth on, as the
    op's role says (docs/architecture/document-sources.md, Threat model). It reads none of
    the namespace's own rows, so no namespace gate decides it. With `document`, only the
    rows about that document (`_mirror_match`); a blank one is refused, as `audit.list`
    refuses it, and the answer names the hashes its rows matched on (`_matched_on`). A
    mirror the caller's label scope leaves a row of out is not read, and the answer then
    says rows were left out (`documents_withheld`)."""
    authz.require_platform_admin(
        "Reading the purges in a namespace's mirrors needs a platform admin."
    )
    if input.document is not None and not input.document.strip():
        raise ValidationError("document: give the document's address or a link to it")
    held = await _mirrors_of(input.org, input.namespace)
    nothing = audit_repo.DocumentMatch([], [], [], {})
    if not held:
        matched = _matched(nothing) if input.document is not None else {}
        return AuditListOutput(rows=[], next_cursor=None, **matched)
    # Every row here names one document, so a mirror the caller's label scope leaves a row
    # of out serves none: it is not read, and the answer says rows were left out, decided
    # from the scope and the mirrors alone. Decided as a page's filter is
    # (`audit_pages.decided`): the answer notes the scopes of the rows it serves.
    kept = await audit_pages.decided(audit_label.whole_namespaces(input.org, held))
    whole = [m for m in held if m in kept]
    withheld = True if len(whole) < len(held) else None
    if not whole:
        matched = _matched(nothing) if input.document is not None else {}
        return AuditListOutput(rows=[], next_cursor=None, **matched, documents_withheld=True)
    document = None
    if input.document is not None:
        document = await _mirror_match(input.org, input.namespace, input.document, whole)
    read = partial(
        audit_repo.list_page,
        input.org,
        # In the sort key's ranges of (org, mirror, event_type).
        scope_where=" AND namespace IN {mirrors:Array(String)}",
        scope_params={"mirrors": whole},
        event_type=PURGED,
        since=input.since,
        until=input.until,
        purged=document,
        ch=get_client(),
    )
    # Filled past the rows the caller is not served and sealed, as `handle_audit_list` pages.
    listing = list_scope(input, "audit.mirror_purges")
    before = audit_pages.opened(listing, input.cursor) if input.cursor else None
    page, after = await audit_pages.filled(
        input.org,
        read,
        partial(audit_pages.served, input.org),
        audit_pages.first_writes(input.limit),
        before,
        size=input.limit,
    )
    matched = _matched_on(document, page) if document is not None else {}
    rows = await _answered(input.org, page)
    _under_namespace(rows, held, input.namespace)
    next_cursor = audit_pages.seal(listing, after) if after is not None else None
    # Every row is a mirror's, whatever the projection.
    project_rows(rows, AuditListRow, input.fields, always=frozenset({"ts", "mirror"}))
    return AuditListOutput(
        rows=rows, next_cursor=next_cursor, **matched, documents_withheld=withheld
    )
