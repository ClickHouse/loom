"""`audit.reads`: read receipts, newest first, to whoever administers the namespace read.

A namespace's admin reads its ordinary receipts; an org-wide admin those of every
namespace its org-wide view administers; a platform admin also the org's private receipts,
as codes and ids. Filters narrow that view and never widen it. Reading receipts writes no
audit row, as reading the audit log writes none: a call admitted to a restricted namespace
leaves the access row the transport writes for every such call.

`reads_scope` is the one rule for which receipts a caller sees, and `receipt_filters` the
call's filters as bound terms; the store reads the rows they admit newest first a page at
a time (`receipts.read_page`), or in each table's key order for a file of receipts
(`receipts.read_export_page`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from server.auth import aliases, authz, context, machines, sharing
from server.auth.directory import ClassificationUnavailable, directory, repositories_read_once
from server.auth.fail_closed import note_answered_unverified
from server.auth.jwt import AuthInfo
from server.core.ch import get_client
from server.core.ch_params import none_of
from server.core.cursor_envelope import filters_digest
from server.core.cursors import decode_bound_cursor, encode_bound_cursor, not_issued
from server.core.datetimes import (
    UNIX_EPOCH,
    as_aware_utc,
    fits_datetime_column,
    to_naive_utc,
    utc_now,
)
from server.core.errors import AuthInsufficientError, PreconditionFailedError, ValidationError
from server.core.naming import is_mirror_name, present
from server.core.principals import COLLECTION_PREFIX, subject_in
from server.core.read_envelope import NextCall
from server.identity.app.policy_gate import gate_row
from server.insights.api.models_reads import AuditReadsInput, AuditReadsOutput, ReceiptRow
from server.insights.store import receipts
from server.memory.app.read_receipts import MIGRATION_V2
from server.operations.base import Role
from server.settings import settings

OP = "audit.reads"
# The window a call that names no `since` reads: a page reads the narrow columns of the
# months its window touches, so the default stays short. Not a setting: a request option's
# default, which a caller widens up to the receipt retention.
DEFAULT_WINDOW = timedelta(hours=24)
# An org-wide view keeps only the collections with an admin grant in their tree:
# `every_namespace_scope` keeps every collection the caller can read.
_ADMIN_COLLECTIONS = (
    " AND (NOT startsWith(namespace, {col_prefix:String})"
    " OR namespace IN {col_admin:Array(String)})"
)
_NOT_ADMIN = "Reading a namespace's read receipts needs its admin."
_NO_NAMESPACE = (
    "You administer no namespace in this organization, so it has no read receipts to show you."
)


def whole_second(at: datetime) -> datetime:
    """`at` in aware UTC, whatever its offset, rounded up to a whole second: `ts` holds
    whole seconds, so a bound rounded up keeps exactly the rows the exact bound keeps. A
    bound that a `DateTime` column does not hold, before or after the rounding, is refused
    before any arithmetic on it."""
    if fits_datetime_column(at):
        at = to_naive_utc(at).replace(tzinfo=UTC)
        at = at.replace(microsecond=0) + receipts.TS_STEP if at.microsecond else at
        if fits_datetime_column(at):
            return at
    raise ValidationError(
        "since and until must fall between 1970-01-01 and 2106-02-07.", reason="window_invalid"
    )


def _window(input: AuditReadsInput) -> tuple[datetime, datetime]:
    """[since, until) as read: until defaults to now and since to until less
    `DEFAULT_WINDOW`; a since older than the receipt retention starts at the oldest receipt
    kept, and none starts before the epoch, where `ts` begins. An empty window is refused
    before any read."""
    until = whole_second(input.until or utc_now())
    since = whole_second(input.since) if input.since else until - DEFAULT_WINDOW
    since = max(since, until - timedelta(days=settings.retention_read_receipts_days), UNIX_EPOCH)
    if until <= since:
        raise ValidationError(
            "The window ends at or before it starts. Send since before until.",
            reason="window_invalid",
        )
    return since, until


async def _admin_on(org: str, namespace: str) -> bool:
    """Whether the caller administers `namespace`; a check that could not be read refuses
    and marks the request the server's."""
    reach = await authz.row_reach(org, namespace, Role.ADMIN)
    if reach is None:
        note_answered_unverified()
    return bool(reach)


async def _refused(gate: authz.CachedGate, names: Sequence[str], role: Role) -> set[str]:
    """Those of `names` the gate refuses the caller at `role`, as it decides a named
    namespace (`row_in_scope`, `_admin_on`), from grant maps read once each. A refusal
    whose read failed marks the request the server's (`authz.CachedGate`): its view is
    narrower than the caller's reach."""
    with repositories_read_once(names):
        return {ns for ns in names if not await gate.admits(ns, role)}


def _write_claim(auth: AuthInfo, org: str) -> list[str] | None:
    """The namespaces of `org` the token's `ns_write` claim keeps its admin check to, as it
    keeps every check at writer and above, a platform or org admin's reach and a `*` claim
    included (`AuthorizationClaims.can_write`): None where nothing keeps it, with no such
    claim or one of `*` in the token's org; none in another org (`claims_org`)."""
    if not auth.write_namespaces:
        return None
    if not auth.claims_org(org):
        return []
    if "*" in auth.write_namespaces:
        return None
    return [ns for ns in auth.write_namespaces if present(ns)]


def _admin_on_the_org(auth: AuthInfo, org: str) -> bool:
    """Whether the gate admits `auth` at admin on every namespace of `org` but those
    `_kept_unadministered` asks it about and the collections: a caller that reads the org
    whole (`context.reads_every_namespace`), or a flat `*` claim of `org` with the admin
    role (`context.flat_star_claim`), which the gate admits at admin there as it admits an
    org admin's."""
    return context.reads_every_namespace(auth, org) or (
        context.flat_star_claim(auth) and auth.org == org and auth.has_role(Role.ADMIN)
    )


async def _kept_unadministered(
    gate: authz.CachedGate, org: str, hidden: Sequence[str]
) -> list[str] | None:
    """The namespaces of `org` an org-wide view keeps (all but `hidden`) that the caller
    does not administer, of those the gate may refuse it at admin: the restricted
    namespaces and the repositories, and where a `*` claim rather than an org admin's
    reach admits it (`authz.org_reach`), the namespaces the claim names, each capped at a
    live grant there (`authz.claim_cap`). `every_namespace_scope` keeps each one the caller
    reads. None when the classification cannot be read."""
    try:
        names = {
            *directory().restricted_code_namespaces(org),
            *await directory().restricted_set(org),
            *await directory().repositories(org),
        }
    except ClassificationUnavailable:
        note_answered_unverified()
        return None
    if not authz.org_reach(gate.auth, org):
        names.update(context.named_claims(gate.auth, org))
    return sorted(await _refused(gate, sorted(names.difference(hidden)), Role.ADMIN))


async def _administered_collections(auth: AuthInfo, org: str, readable: list[str]) -> list[str]:
    """The collections of `readable` the caller holds admin on, in their tree."""
    roles = await sharing.roles(auth, org, readable)
    return sorted(ns for ns, role in roles.items() if role is not None and role >= Role.ADMIN)


async def reads_scope(org: str, namespace: str | None) -> receipts.ReadsScope | None:
    """The receipts the request's caller reads in `org`. A named namespace the caller
    cannot read answers None (an empty page, which confirms nothing), one it reads without
    being its admin a 403. With none named: a platform admin's view of every namespace
    `audit.list` shows it, with the org's private store; the view of a caller the gate
    admits at admin on the org whole by an org admin's reach or a `*` claim
    (`_admin_on_the_org`) less the restricted namespaces, repositories, claimed namespaces
    and collections it does not administer; anyone else's view of the namespaces it
    administers among its own and those its write claim names, a 403 when there are none.
    A write claim keeps a platform or org admin's token to that view too (`_write_claim`)."""
    if namespace is not None:
        # The check notes the namespace it admits the caller on, and the transport writes
        # its restricted-access row once the handler has answered (`gates.handled`).
        if not await authz.row_in_scope(org, namespace, files_row=True):
            return None
        if not await _admin_on(org, namespace):
            raise AuthInsufficientError(_NOT_ADMIN)
        await gate_row("audit.reads")
        return receipts.ReadsScope(" AND namespace = {ns:String}", {"ns": namespace})
    auth = context.current_auth()
    claim = None if auth is None else _write_claim(auth, org)
    if auth is None or (claim is None and auth.has_role(Role.PLATFORM_ADMIN)):
        view = await context.every_namespace_scope(org)
        if not view.accessible:
            return None
        return receipts.ReadsScope(view.where, dict(view.params), private=True)
    gate = authz.CachedGate(auth, org)
    if claim is None and _admin_on_the_org(auth, org):
        # One registry read answers the view's repositories and the admin check of each.
        with repositories_read_once():
            view = await context.every_namespace_scope(org)
            if not view.accessible:
                return None
            unadministered = await _kept_unadministered(gate, org, view.hidden)
        if unadministered is None:
            return None
        where = view.where
        params: dict[str, Any] = dict(view.params)
        if unadministered:
            term, bound = none_of("namespace", unadministered, "ns_unadmin")
            where += f" AND {term}"
            params |= bound
        # Of the collections the view keeps, as `every_namespace_scope` read them, those the
        # caller administers.
        params |= {
            "col_prefix": COLLECTION_PREFIX,
            "col_admin": await _administered_collections(auth, org, view.collections()),
        }
        return receipts.ReadsScope(where + _ADMIN_COLLECTIONS, params)
    # Never `resolve_org_scope` alone: a member's list holds its viewer namespaces too.
    member = await context.rollup_member_namespaces(org)
    # The write claim admits its names at admin where the token reads them, as its `*`
    # claim or own reach does, though the member list names none of them.
    claimed = sorted(set(claim or ()).difference(member))
    unread = await _refused(gate, claimed, Role.VIEWER)
    candidates = sorted({*member, *claimed}.difference(unread))
    refused = await _refused(gate, candidates, Role.ADMIN)
    administered = [ns for ns in candidates if ns not in refused]
    if not administered:
        raise AuthInsufficientError(_NO_NAMESPACE)
    return receipts.ReadsScope(
        " AND namespace IN {ns_list:Array(String)}", {"ns_list": administered}
    )


async def receipt_filters(input: AuditReadsInput) -> tuple[str, dict[str, Any]]:
    """The call's filters as bound terms. A person matches under every spelling the
    directory ties to it; a directory that cannot be read raises, and a person more pairs
    name than `aliases.spellings` reads is refused with 409, so the read never guesses."""
    person = None
    if input.person:
        try:
            person = sorted({s.lower() for s in await aliases.spellings(input.org, input.person)})
        except aliases.TooManySpellings as e:
            raise PreconditionFailedError(
                f"more than {aliases.WHOLE_TIE_ROWS:,} pairs of handle and address name this "
                "person, more than the read matches: filter by the exact readers in `actor`; "
                "no filter matches the other places a read names such a person",
                reason="too_many_spellings",
            ) from e
    return receipts.filter_where(
        actor=input.actor,
        bot=input.bot,
        person=person,
        source_id=input.source_id,
        item=(input.item.kind, input.item.key) if input.item else None,
        request_id=input.request_id,
        run_id=input.run,
    )


def _filters_as_given(input: AuditReadsInput) -> dict[str, Any]:
    """The filters a continuation's digest binds. `run` joins them only when sent, so a
    cursor of a call without it digests alike on a build that does not know the field."""
    filters = input.model_dump(
        mode="json", include={"actor", "bot", "person", "source_id", "item", "request_id"}
    )
    if input.run is not None:
        filters["run"] = input.run
    return filters


def _cursor_scope(
    auth: AuthInfo | None,
    input: AuditReadsInput,
    filters: dict[str, Any],
    since: datetime,
    until: datetime,
) -> list[str]:
    """What a continuation is bound to: the caller, the org and namespace, the filters and
    the window as resolved."""
    digest = filters_digest({**filters, "since": since, "until": until})
    caller = subject_in(auth, input.org) if auth else ""
    return [OP, caller, input.org, input.namespace or "", digest]


def _next_call(
    input: AuditReadsInput,
    auth: AuthInfo | None,
    filters: dict[str, Any],
    since: datetime,
    until: datetime,
    last: ReceiptRow,
) -> NextCall:
    """The call for the page after `last`: the same arguments with the resolved window and
    a cursor carrying the position and the instant it was issued, under the MAC."""
    issued = int(utc_now().timestamp())
    cursor = encode_bound_cursor(
        _cursor_scope(auth, input, filters, since, until),
        as_aware_utc(last.ts),
        f"{last.receipt_id}/{issued}",
    )
    arguments = input.model_dump(mode="json", exclude_none=True, exclude={"cursor"})
    return NextCall(
        op=OP,
        arguments={
            **arguments,
            "since": since.isoformat(),
            "until": until.isoformat(),
            "cursor": cursor,
        },
    )


def _decode(
    cursor: str,
    auth: AuthInfo | None,
    input: AuditReadsInput,
    filters: dict[str, Any],
    since: datetime,
    until: datetime,
) -> tuple[datetime, str]:
    """A continuation's position (ts, receipt_id). One of another caller, edited, or sent
    with other filters or another window is refused as not issued; one past the
    continuation lifetime after its page as expired."""
    ts, extra = decode_bound_cursor(cursor, _cursor_scope(auth, input, filters, since, until))
    receipt_id, _, issued = extra.rpartition("/")
    if not receipt_id or not issued.isdigit():
        raise not_issued()
    ttl = settings.search_page_ttl_s
    if utc_now().timestamp() - int(issued) > ttl:
        raise ValidationError(
            f"This continuation expired {ttl} seconds after its page was served"
            " (search_page_ttl_s); start again from the first page.",
            reason="page_expired",
        )
    return as_aware_utc(ts), receipt_id


def _shape_private(row: dict[str, Any]) -> ReceiptRow:
    """A private receipt as codes and ids: a mirror shows as `mirror` and any other name
    as `private`, with no version and no content hash."""
    namespace = "mirror" if is_mirror_name(str(row["namespace"])) else "private"
    return ReceiptRow(**{**row, "namespace": namespace, "version": None, "content_sha256": None})


def receipt_row(row: dict[str, Any]) -> ReceiptRow:
    """A row of either store as `audit.reads` answers it."""
    return _shape_private(row) if row["store"] == "private" else ReceiptRow(**row)


async def handle_audit_reads(input: AuditReadsInput) -> AuditReadsOutput:
    # Every live process reads the private store and the reader columns first.
    await machines.require_fleet_cached(MIGRATION_V2)
    since, until = _window(input)
    scope = await reads_scope(input.org, input.namespace)
    if scope is None:
        return AuditReadsOutput(rows=[], since=since, until=until)
    auth = context.current_auth()
    filters = _filters_as_given(input)
    before = _decode(input.cursor, auth, input, filters, since, until) if input.cursor else None
    where, params = await receipt_filters(input)
    page = await receipts.read_page(
        input.org,
        scope,
        where,
        params,
        since=since,
        until=until,
        before=before,
        limit=input.limit + 1,  # one more than a page: another page follows
        ch=get_client(),
    )
    rows = [receipt_row(r) for r in page[: input.limit]]
    more = len(page) > input.limit
    return AuditReadsOutput(
        rows=rows,
        since=since,
        until=until,
        private_read=scope.private,
        next=_next_call(input, auth, filters, since, until, rows[-1]) if more else None,
    )
