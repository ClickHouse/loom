"""The evidence pack's section readers. Each calls the read its section copies in-process,
as the current caller, so every row is scoped and masked as that read answers it; a reader
adds no filter of its own but the window. The one exception is `canaries`, which reads the
deployment's security canary rows from their store, for a platform admin alone. Each row is
projected through `ALLOWLIST`: the audit and canary rows' keys are listed by hand, so a
field `audit.list` or the canary store gains reaches no pack until it is listed here; the
receipts and erasure receipts keep their models' fields less the dropped hash fields, so a
field those models gain reaches every pack, and `tests/unit/test_compliance_allowlist.py`
refuses any name that reads as a hash, secret or content.

The access sections (`grants`, `bots`, `credentials`, `governance`) copy what their
listings answer the caller at the export, whatever the window: each per-namespace read is
called on the namespaces the caller's org-wide reads admit (`in_scope`, read once a pack),
in name order, a few namespaces at once, through its op's own gate at its role, so a
namespace the gate refuses adds nothing and leaves no mark. A read that hid what it
should have answered because a read it needed failed stops the pack. Their rows' keys are
all listed by hand. `residency` reads no org's rows: the deployment's statement, then its
stores, its model, rerank and extractor endpoints and its trace destinations as its
settings name them (`residency_places`), the same in every pack.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Final, Protocol

from pydantic import TypeAdapter

from server.auth import authz, fail_closed, machines
from server.auth.context import admitted, current_auth, resolve_org_scope
from server.auth.jwt import AuthInfo
from server.clients import gdrive, github_issues, linear, notion, recording, slack
from server.core.background import gather_or_cancel
from server.core.ch import get_client, query_step_tag
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.embedding_space import configured_provider
from server.core.errors import BackendUnavailableError
from server.core.provider_keys import RERANK_KEY_NAMES, rerank_key
from server.embedding import gemini
from server.erasure.app import as_caller as erasures
from server.erasure.app import ledger_reads
from server.identity.app import account_admin, admin_users
from server.identity.app.restricted_access import note_restricted_access
from server.insights.api.models_reads import ReceiptRow
from server.insights.app.audit import org_wide_pages, org_wide_scope
from server.insights.app.reads import reads_scope, receipt_row, whole_second
from server.insights.domain.compliance import (
    ROW_BYTES,
    PackRole,
    Place,
    Window,
    dsn_host,
    host_of,
    residency_rows,
)
from server.insights.store import compliance as store
from server.insights.store import receipts
from server.insights.store import security_canary as canary_store
from server.insights.store.receipts import ReadsScope
from server.knowledge.domain.sources import WORKER_KIND
from server.llm.client import provider_key_missing
from server.memory.app import rerank
from server.operations.base import Role
from server.settings import settings
from server.settings.catalog import upper_bound

PAGE = 500  # not a setting: rows per receipt or erasure read, the most an erasure.list page
# not a setting: rows per audit statement. A page reads its month's rows older than its
# keyset, so a month of m rows costs about m**2 / (2 * AUDIT_PAGE) rows read.
AUDIT_PAGE = 5_000
STATUS_READS = 4  # not a setting: erasure.status reads of one page in flight at once
PAGE_CANARIES = 1000  # not a setting: canary rows per keyset read
# not a setting: namespaces whose listings a section reads at once, kept in name order.
NAMESPACE_READS = 4
# The live source fields a governance row is built from, so the listing reads no
# operation, breaker, rate or pending spec. A field a live row gains reaches the
# governance file only once it is named here and in `ALLOWLIST["governance"]`. `tier`
# and `tier_check` as `live.source.list` serves them: an override's reason to a
# namespace admin alone.
LIVE_FIELDS: Final = (
    "name",
    "engine",
    "credential_mode",
    "host",
    "tier",
    "tier_check",
)
# The transport a restricted namespace's access row names for a read the pack makes.
PACK_TRANSPORT: Final = "compliance.pack"
SCOPE_UNREAD: Final = "the namespaces of org {org} the caller reads could not be told"
# The hosted model API roots, by the provider whose key a call to one sends.
HOSTED_ROOTS: Final[Mapping[str, str]] = {
    "openai_base_url": "openai",
    "anthropic_base_url": "anthropic",
}
_TIME: Final = TypeAdapter(datetime)

# The upstream each native source kind reads, by the origin its client module pins: the
# host a `governance` row names for a source of that kind.
KIND_ORIGINS: Final[Mapping[str, str]] = {
    "gdrive": gdrive.ORIGIN,
    "github": github_issues.ORIGIN,
    "linear": linear.ORIGIN,
    "notion": notion.ORIGIN,
    "recording": recording.ORIGIN,
    "slack": slack.ORIGIN,
}

# The receipt fields a pack leaves out: a content hash and the digest of the op's input.
READS_DROPPED: Final = frozenset({"content_sha256", "op_digest"})
_HASHED: Final = re.compile(r"sha256|digest|hash", re.IGNORECASE)
# The erasure receipt fields a pack leaves out: any hash or digest the status answers.
ERASURE_DROPPED: Final = frozenset(n for n in erasures.STATUS_FIELDS if _HASHED.search(n))

# The keys each section's rows keep, and under "<section>.<key>" those of a nested row.
ALLOWLIST: Final[dict[str, frozenset[str]]] = {
    "audit": frozenset(
        {"ts", "event_type", "org", "namespace", "actor", "subject", "request_id", "mirror"}
    ),
    "reads_summary": frozenset(
        {"day", "namespace", "operation", "bot", "leg", "person", "receipts", "requests"}
    ),
    "reads": frozenset(ReceiptRow.model_fields) - READS_DROPPED,
    "erasures": erasures.STATUS_FIELDS - ERASURE_DROPPED,
    "canaries": frozenset({"round_id", "check", "result", "detail", "started_at", "ended_at"}),
    **{
        f"erasures.{name}": fields - ERASURE_DROPPED
        for name, fields in erasures.NESTED_FIELDS.items()
    },
    # `grants.list`'s rows, each with its namespace and the person's last activity under
    # any of the spellings the row folds (`also`).
    "grants": frozenset(
        {
            "namespace",
            "subject",
            "also",
            "role",
            "status",
            "pending_role",
            "granted_at",
            "granted_by",
            "last_active",
        }
    ),
    # The bot registry's rows as `/v1/admin/bots.list` lists them, then `delegation.list`'s.
    "bots": frozenset(
        {
            "name",
            "active",
            "namespace_roles",
            "key",
            "issuer",
            "max_token_s",
            "max_agents",
            "max_access_token_s",
            "platform_admin",
            "flags",
            "consent_id",
            "bot",
            "person",
            "kind",
            "namespaces",
            "audiences",
            "granted_at",
            "expires_at",
        }
    ),
    "bots.flags": frozenset(
        {
            "read_only",
            "grants_only",
            "grants_only_max_role",
            "acting_for",
            "require_audience",
            "companion_writer",
            "declares_derivation",
            "delegation",
        }
    ),
    "credentials": frozenset(
        {
            "credential_id",
            "kind",
            "org",
            "owner_scope",
            "namespace",
            "holder",
            "owner",
            "held_by",
            "reference",
            "feed",
            "scope",
            "verified_at",
            "sealed_at",
            "age_days",
            "overdue",
            "root",
            "uses",
            "uses_total",
        }
    ),
    "credentials.holder": frozenset({"kind", "namespace", "name"}),
    "credentials.reference": frozenset(
        {"worker_subject", "worker_id", "connection_id", "generation"}
    ),
    "credentials.feed": frozenset(
        {"reference", "provider", "last_run_at", "ok", "error", "last_run"}
    ),
    "credentials.uses": frozenset({"kind", "namespace", "name", "role"}),
    # Sources and live registrations with their upstream host, the tracker sources, and
    # the legal holds; `tier` and `tier_check` as `knowledge.source.list` and
    # `live.source.list` serve them.
    "governance": frozenset(
        {
            "namespace",
            "name",
            "kind",
            "engine",
            "upstream_host",
            "held_by",
            "reader",
            "credential_mode",
            "access",
            "retention_days",
            "retention_scope",
            "effective_retention",
            "backfill_days",
            "retention_pending",
            "retention_unreadable",
            "on_hold",
            "hold_ids",
            "rule_counts",
            "excluded_items",
            "tier",
            "tier_check",
            "pending_changes",
            "rules",
            "hold_id",
            "state",
            "placed_by",
            "placed_at",
            "released_at",
        }
    ),
    "governance.effective_retention": frozenset({"days", "owner", "clock"}),
    "governance.pending_changes": frozenset({"id", "cause", "deletes_at", "documents"}),
    "governance.rules": frozenset(
        {
            "rule_id",
            "kind",
            "created_by",
            "created_at",
            "removed",
            "excluded",
            "unchecked",
            "pending_change",
        }
    ),
    "governance.tier_check": frozenset({"state", "tier", "deployment_tier", "override"}),
    "governance.tier_check.override": frozenset({"tier", "deployment_tier", "by", "at", "reason"}),
    "residency": frozenset({"kind", "statement", "setting", "host", "region"}),
}
# The nested maps of a name to a count of rows, kept with their integer values only.
COUNT_MAPS: Final = frozenset(
    {
        *(f"erasures.{name}" for name in erasures.COUNT_MAPS),
        "governance.rule_counts",
        "governance.excluded_items",
    }
)


def role_of(auth: AuthInfo | None) -> PackRole:
    """The role a pack is written for: a platform admin's, or the auth-off single user's,
    or an org admin's."""
    return "platform_admin" if auth is None or auth.has_role(Role.PLATFORM_ADMIN) else "org_admin"


def _nested(value: Any) -> bool:
    return isinstance(value, Mapping) or (
        isinstance(value, list) and any(isinstance(v, Mapping | list) for v in value)
    )


def project(section: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` with only the keys `ALLOWLIST[section]` names; a key outside it is dropped,
    never renamed. A nested object, or a list of them, under key k is projected through
    `ALLOWLIST[f"{section}.{k}"]`, recursively, and dropped when none is listed; a count
    map keeps its integer values. A list of plain values is kept as it is."""
    allowed = ALLOWLIST[section]
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key not in allowed:
            continue
        path = f"{section}.{key}"
        if path in COUNT_MAPS:
            if isinstance(value, Mapping):
                out[key] = {
                    str(k): v
                    for k, v in value.items()
                    if isinstance(v, int) and not isinstance(v, bool)
                }
            elif value is None:
                out[key] = None
        elif not _nested(value):
            out[key] = value
        elif path in ALLOWLIST:
            if isinstance(value, Mapping):
                out[key] = project(path, value)
            else:
                out[key] = [project(path, v) for v in value if isinstance(v, Mapping)]
    return out


class SectionReader(Protocol):
    name: str

    async def estimate(self, org: str, window: Window) -> int:
        """Bytes the section's file is expected to hold."""
        ...

    def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        """Pages of projected rows in the read's own order, at least one (empty when the
        window holds none); raises on any read failure. The first page is read before the
        stream starts, while the files before it are still to be written: a reader holds
        no statement open across it."""
        ...


class _Audit:
    """`audit.list` over the window with no namespace named: the org-wide view of every
    namespace the caller reads, newest first. Read a calendar month at a time: a month is
    the table's partition, so a page re-reads only its own month's older rows, never the
    window's."""

    name = "audit"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await org_wide_scope(org)
        if scope is None:
            return 0
        where, params = scope
        return await store.audit_estimate(org, where, params, window, row_bytes=ROW_BYTES["audit"])

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        scope = await org_wide_scope(org)
        if scope is None:
            yield []
            return
        for lo, hi in reversed(receipts.months(window.since, window.until)):
            async for page in org_wide_pages(org, scope, since=lo, until=hi, limit=AUDIT_PAGE):
                yield [project("audit", r.model_dump(mode="json")) for r in page]


async def _reads_scope(org: str) -> ReadsScope | None:
    """The receipts the caller reads in the org, by the one rule `audit.reads` follows."""
    return await reads_scope(org, None)


class _ReadsSummary:
    """The receipts `audit.reads` answers the caller over the window, counted by day,
    namespace, operation, bot, leg and person, oldest day first. Each month is one streamed
    statement, so the first page is empty once the scope resolves: a month's statement
    opens only when its file is written, never held open while the files before it stream.
    The plan's estimate has read the same scope over the same window."""

    name = "reads_summary"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await _reads_scope(org)
        if scope is None:
            return 0
        groups = await receipts.summary_estimate(
            org,
            scope,
            since=whole_second(window.since),
            until=whole_second(window.until),
            ch=get_client(),
        )
        return groups * ROW_BYTES["reads_summary"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        scope = await _reads_scope(org)
        yield []
        if scope is None:
            return
        summary = receipts.summary_page(
            org,
            scope,
            since=whole_second(window.since),
            until=whole_second(window.until),
            ch=get_client(),
        )
        # Closed with this reader, so a pack cut mid-month gives its statement back now.
        async with aclosing(summary) as pages:
            async for page in pages:
                yield [project("reads_summary", g) for g in page]


class _Reads:
    """The receipts `audit.reads` answers the caller over the window, in each receipt
    table's key order, each page starting at the previous page's key."""

    name = "reads"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await _reads_scope(org)
        if scope is None:
            return 0
        n = await receipts.count_window(
            org,
            scope,
            since=whole_second(window.since),
            until=whole_second(window.until),
            ch=get_client(),
        )
        return n * ROW_BYTES["reads"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        scope = await _reads_scope(org)
        if scope is None:
            yield []
            return
        after: receipts.ExportPosition | None = None
        while True:
            rows, after = await receipts.read_export_page(
                org,
                scope,
                "",
                {},
                since=whole_second(window.since),
                until=whole_second(window.until),
                after=after,
                limit=PAGE,
                ch=get_client(),
            )
            yield [project("reads", receipt_row(r).model_dump(mode="json")) for r in rows]
            if after is None:
                return


class _Erasures:
    """Each erasure `erasure.list` shows the caller, requested in the window, as
    `erasure.status` answers it: newest first."""

    name = "erasures"

    async def _ids(self, org: str, window: Window) -> AsyncGenerator[list[str], None]:
        cursor: str | None = None
        while True:
            rows, cursor = await erasures.requested_page(org, cursor=cursor, limit=PAGE)
            times = [(eid, as_aware_utc(at)) for eid, at in rows]
            yield [eid for eid, at in times if window.since <= at < window.until]
            # Newest first: a page that reached before the window ends the walk.
            if cursor is None or any(at < window.since for _, at in times):
                return

    async def estimate(self, org: str, window: Window) -> int:
        n = 0
        async for ids in self._ids(org, window):
            n += len(ids)
        return n * ROW_BYTES["erasures"]

    async def _batches(self, org: str, window: Window) -> AsyncGenerator[list[str], None]:
        """The ids `_ids` lists, the first `STATUS_READS` of them alone: the probe reads
        that batch, enough to prove the read, and the rest as the file is written."""
        first = True
        async for ids in self._ids(org, window):
            if first:
                first = False
                yield ids[:STATUS_READS]
                ids = ids[STATUS_READS:]
            if ids:
                yield ids

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        gate = asyncio.Semaphore(STATUS_READS)

        async def status(erasure_id: str) -> dict[str, Any] | None:
            async with gate:
                return await erasures.status(erasure_id)

        async for ids in self._batches(org, window):
            # Read side by side, kept in the list's order; one failure cancels the rest.
            async with asyncio.TaskGroup() as reads:
                found = [reads.create_task(status(i)) for i in ids]
            yield [project("erasures", s) for t in found if (s := t.result()) is not None]


class _Canaries:
    """The deployment's security canary rounds started in the window, those of
    `security_canary_org` whatever org the pack is of, in the table's key order, each page
    after the previous page's last key: what a platform admin reads of the canary. An org
    admin's pack holds one empty page, the same in every org admin's pack.

    The rows are read from this server's store, which holds them only on the cell that
    takes security_canary_org's work, where the rounds run: a pack exported on another
    cell holds an empty page."""

    name = "canaries"

    @staticmethod
    def _org() -> str:
        """The canary org whose rounds the caller reads, as the pack's role says: the
        platform admin's; '' for an org admin."""
        if role_of(current_auth()) != "platform_admin":
            return ""
        return settings.security_canary_org

    async def estimate(self, org: str, window: Window) -> int:
        canary_org = self._org()
        if not canary_org:
            return 0
        n = await canary_store.count_between(canary_org, window.since, window.until)
        return n * ROW_BYTES["canaries"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        canary_org = self._org()
        if not canary_org:
            yield []
            return
        after: tuple[datetime, str, str] | None = None
        while True:
            rows = await canary_store.results_between(
                canary_org, window.since, window.until, after=after, limit=PAGE_CANARIES
            )
            yield [project("canaries", _canary_row(r)) for r in rows]
            if len(rows) < PAGE_CANARIES:
                return
            last = rows[-1]
            after = (last["started_at"], str(last["round_id"]), str(last["check"]))


def _canary_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A canary row with its times in the pack's time format, as JSON values."""
    return {
        **row,
        "started_at": iso_utc_ms(row["started_at"]),
        "ended_at": iso_utc_ms(row["ended_at"]),
    }


class _Scopes:
    """Each org's namespaces in scope, read once: the first caller reads them while the
    others wait, and a read that fails is read again by the next."""

    def __init__(self) -> None:
        self._reading = asyncio.Lock()
        self._names: dict[str, list[str]] = {}

    async def of(self, org: str) -> list[str]:
        async with self._reading:
            if org not in self._names:
                self._names[org] = await _read_scope(org)
            return self._names[org]


# The namespaces in scope of the pack being made (`cache_scope_for_pack`); None outside a
# pack.
_pack_scopes: ContextVar[_Scopes | None] = ContextVar("compliance_pack_scopes", default=None)


def cache_scope_for_pack() -> None:
    """From here on in this context, and in the tasks it starts, `in_scope` reads each
    org's namespaces in scope once: `compliance.plan_window` calls it, so the pack's plan,
    the route's probe and its stream, which run in the request's context, walk one list.
    Outside a pack, each `in_scope` call reads the list again."""
    _pack_scopes.set(_Scopes())


async def in_scope(org: str) -> list[str]:
    """The namespaces `org` holds rows in that the caller's org-wide reads admit, as
    `audit.list` admits them, sorted: the one list every per-namespace section walks. It is
    read once a pack only after `compliance.plan_window` has run in this context
    (`cache_scope_for_pack`); before that, and outside a pack, each call reads it again."""
    scopes = _pack_scopes.get()
    return await _read_scope(org) if scopes is None else await scopes.of(org)


async def _read_scope(org: str) -> list[str]:
    """`in_scope`'s list, read. BackendUnavailableError when the scope left a namespace out
    because a read it needed failed, which it does without failing: a grant (the namespace
    whose grant was not read is hidden), or the restricted set or the repository registry
    (every namespace is)."""
    read = fail_closed.noting_failures(resolve_org_scope(org))
    (scope, cut), unverified = await fail_closed.noting_unverified(read)
    if cut or unverified:
        raise BackendUnavailableError(SCOPE_UNREAD.format(org=org))
    return await admitted(scope, await ledger_reads.org_namespaces(org))


async def answer(name: str, org: str, namespace: str | None, **args: Any) -> dict[str, Any] | None:
    """Op `name`'s answer to the caller's own call, as JSON: its gate at its role on
    `namespace` (None for a read of the org), the access row the gate leaves for a
    restricted namespace, then its handler, its statements tagged as a step of the pack's.
    None when either refuses the caller, so what it refuses adds nothing and leaves no
    mark. A refusal made because a read the check needed failed (`unverified`), and an
    answer that hid a row for that reason (`fail_closed.noting_unverified`), are the
    server's failure: they raise, as any other failure does, and the pack stops."""
    # Imported here: the registry imports every plane's ops, this module's among them.
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME[name]
    sent = {"org": org, **({} if namespace is None else {"namespace": namespace}), **args}
    auth = current_auth()
    try:
        await authz.check_authorized(
            auth,
            op.required_role,
            org,
            namespace,
            deployment_scoped=op.deployment_scoped,
            row_scoped=op.row_scoped,
        )
        await note_restricted_access(
            auth, op=name, org=org, namespace=namespace, transport=PACK_TRANSPORT
        )
        # A handler that names its own query tag keeps it for its own statements alone.
        with query_step_tag(name):
            out, cut = await fail_closed.noting_unverified(op.handler(op.input_model(**sent)))
    except PermissionError as e:
        if getattr(e, "unverified", False):
            raise BackendUnavailableError(f"{name}: a read its check needed failed") from e
        return None
    if cut:
        raise BackendUnavailableError(f"{name}: a read its answer needed failed")
    return out.model_dump(mode="json")


def largest_page(name: str) -> int:
    """The most rows op `name`'s listing answers a page, its input's `limit` bound: a
    section asks for that many, so it reads as few pages as it may."""
    from server.operations.registry import OPERATIONS_BY_NAME

    return upper_bound(OPERATIONS_BY_NAME[name].input_model, "limit")


async def _paged(
    name: str, org: str, namespace: str | None, key: str, **args: Any
) -> AsyncGenerator[list[dict[str, Any]], None]:
    """The rows under `key` of each page of op `name`'s listing as the caller reads it
    (`answer`), each page its largest, following `next_cursor` to the last page; none when
    it refuses the caller."""
    args["limit"] = largest_page(name)
    while (out := await answer(name, org, namespace, **args)) is not None:
        yield out[key]
        if not (cursor := out["next_cursor"]):
            return
        args["cursor"] = cursor


async def _by_namespace[T](
    namespaces: list[str], read: Callable[[str], Awaitable[T]]
) -> AsyncGenerator[list[T], None]:
    """`read(ns)` of each of `namespaces`, in their order, `NAMESPACE_READS` of them read at
    once and yielded together; the first that fails stops the others and raises."""
    for at in range(0, len(namespaces), NAMESPACE_READS):
        yield await gather_or_cancel(*(read(ns) for ns in namespaces[at : at + NAMESPACE_READS]))


class _Listing:
    """A section of what the caller's listings answer at the export, whatever the window:
    `_rows` yields its projected pages. The estimate counts the first page alone: the
    access files are small beside the size limit, which the stream holds the pack to as
    it writes."""

    name: str

    def _rows(self, org: str) -> AsyncGenerator[list[dict[str, Any]], None]:
        raise NotImplementedError

    async def estimate(self, org: str, window: Window) -> int:
        async with aclosing(self._rows(org)) as rows:
            first: list[dict[str, Any]] = await anext(rows, [])
        return len(first) * ROW_BYTES[self.name]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        empty = True
        async with aclosing(self._rows(org)) as rows:
            async for page in rows:
                empty = False
                yield page
        if empty:
            yield []


def _json_time(at: datetime | None) -> str | None:
    """`at` as a JSON value, as an op's answer serializes it."""
    return None if at is None else _TIME.dump_python(at, mode="json")


class _Grants(_Listing):
    """`grants.list` on each namespace in scope, its pages in the read's order, each row
    with its namespace and the person's `last_active`: the latest that `admin.users` lists
    for the row's subject and the other spellings it folds (`also`), read for every
    subject of the org in one statement before the first namespace
    (`admin_users.last_active_by_subject`). The estimate reads the scope the walk reads,
    then is `admin.users`' count of users times its first page's grants per user."""

    name = "grants"

    async def estimate(self, org: str, window: Window) -> int:
        # Read for its refusal alone: a scope the walk cannot tell refuses the plan too.
        await in_scope(org)
        first = await answer(
            "admin.users",
            org,
            None,
            include_service_accounts=True,
            limit=largest_page("admin.users"),
        )
        if first is None or not first["users"]:
            return 0
        per_user = sum(len(u["grants"]) for u in first["users"]) / len(first["users"])
        return round(int(first["total"]) * per_user) * ROW_BYTES["grants"]

    async def _rows(self, org: str) -> AsyncGenerator[list[dict[str, Any]], None]:
        async def grants(ns: str) -> list[list[dict[str, Any]]]:
            async with aclosing(_paged("grants.list", org, ns, "rows")) as listed:
                return [[{**r, "namespace": ns} for r in page] async for page in listed]

        def latest(row: Mapping[str, Any]) -> str | None:
            spellings = (row["subject"], *row.get("also", ()))
            return _json_time(max((active[s] for s in spellings if s in active), default=None))

        namespaces = await in_scope(org)
        active = await admin_users.last_active_by_subject(org) if namespaces else {}
        async for read in _by_namespace(namespaces, grants):
            for pages in read:
                for page in pages:
                    yield [project("grants", {**r, "last_active": latest(r)}) for r in page]


class _Bots(_Listing):
    """The org's bots as `/v1/admin/bots.list` lists them to the caller, their registry
    fields alone (`account_admin.registry_bots`): a platform admin's roles the registry's,
    a role on a restricted namespace among them, an org admin's cut to its view. Then each
    consent `delegation.list` shows the caller across the org. The estimate counts the
    bots."""

    name = "bots"

    async def _rows(self, org: str) -> AsyncGenerator[list[dict[str, Any]], None]:
        registered = [r for r in await machines.listed() if r["org"] == org]
        bots = await account_admin.registry_bots(current_auth(), registered)
        yield [project("bots", b) for b in bots]
        consents = _paged("delegation.list", org, None, "delegations", scope="org")
        async with aclosing(consents) as pages:
            async for page in pages:
                yield [project("bots", d) for d in page]


class _Credentials(_Listing):
    """Each credential `credentials.list` lists the caller in the org, with its uses as
    the caller's view shows them, never its value. The estimate counts its first page."""

    name = "credentials"

    async def _rows(self, org: str) -> AsyncGenerator[list[dict[str, Any]], None]:
        listed = _paged("credentials.list", org, None, "credentials", scope="org")
        async with aclosing(listed) as pages:
            async for page in pages:
                yield [project("credentials", c) for c in page]


def _source_row(namespace: str, source: Mapping[str, Any]) -> dict[str, Any]:
    """A `knowledge.source.list` row with its namespace and upstream host: its kind's
    pinned origin, or none for a source a worker holds (the listing's kind `WORKER_KIND`,
    whatever marks it), whose endpoint no read shows."""
    if source.get("kind") == WORKER_KIND:
        return {**source, "namespace": namespace, "upstream_host": "", "held_by": "source_worker"}
    origin = KIND_ORIGINS.get(str(source.get("kind")), "")
    return {**source, "namespace": namespace, "upstream_host": host_of(origin)}


def _live_row(namespace: str, source: Mapping[str, Any]) -> dict[str, Any]:
    """A `live.source.list` row with its namespace and, where the listing shows its host
    (to namespace admins), its upstream host; a host withheld stays absent."""
    shown = source.get("host")
    host = {} if shown is None else {"upstream_host": host_of(str(shown))}
    return {**source, "namespace": namespace, **host}


async def _tracker_rows(org: str, namespaces: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Each source `tracker.source.list` shows the caller, under the first of its
    namespaces in scope, with its host as the listing shows it, by namespace."""
    out = await answer("tracker.source.list", org, None)
    scoped = set(namespaces)
    rows: dict[str, list[dict[str, Any]]] = {}
    for source in out["sources"] if out is not None else []:
        listed = [str(n.get("namespace")) for n in source.get("namespaces") or []]
        ns = next((n for n in listed if n in scoped), None)
        if ns is None:
            continue
        row = {"namespace": ns, "name": source.get("name"), "kind": "tracker"}
        if source.get("host") is not None:
            row["upstream_host"] = host_of(str(source["host"]))
        rows.setdefault(ns, []).append(project("governance", row))
    for found in rows.values():
        found.sort(key=lambda r: str(r["name"]))
    return rows


class _Governance(_Listing):
    """Each namespace in scope's sources (`knowledge.source.list`), live registrations
    (`live.source.list`), tracker sources (`tracker.source.list`) and legal holds, released
    ones too (`knowledge.legal_hold.list`), each source's upstream host as those listings
    show it: only the caller's own org's listings are read, so no other org's upstream is
    named. The estimate is a row a namespace in scope, which reads no listing."""

    name = "governance"

    async def estimate(self, org: str, window: Window) -> int:
        return len(await in_scope(org)) * ROW_BYTES[self.name]

    async def _rows(self, org: str) -> AsyncGenerator[list[dict[str, Any]], None]:
        namespaces = await in_scope(org)
        trackers = await _tracker_rows(org, namespaces)

        async def listed(ns: str) -> list[list[dict[str, Any]]]:
            page: list[dict[str, Any]] = []
            if (sources := await answer("knowledge.source.list", org, ns)) is not None:
                page += [project("governance", _source_row(ns, s)) for s in sources["sources"]]
            # One page: the listing has no cursor, and its largest page holds as many
            # live sources as `live_sources_max_per_namespace` lets a namespace hold.
            live = await answer(
                "live.source.list",
                org,
                ns,
                fields=list(LIVE_FIELDS),
                limit=largest_page("live.source.list"),
            )
            if live is not None:
                page += [project("governance", _live_row(ns, s)) for s in live["sources"]]
            holds = _paged("knowledge.legal_hold.list", org, ns, "holds", include_released=True)
            async with aclosing(holds) as pages:
                held = [[project("governance", h) for h in p] async for p in pages]
            return [[*page, *trackers.get(ns, [])], *held]

        async for read in _by_namespace(namespaces, listed):
            for pages in read:
                for page in pages:
                    yield page


def _endpoint_sends(setting: str, embedder: str) -> bool:
    """Whether a call may go to the model endpoint `setting` names: a hosted API root
    (`HOSTED_ROOTS`) only while its provider's key is set or a workload token stands in for
    it, since a call to a provider with neither runs on the fake client; the embedding
    endpoint only while `embedder` is `compatible`, the one embedder that sends there; any
    other endpoint while it is set."""
    if setting == "embedding_base_url":
        return embedder == "compatible"
    provider = HOSTED_ROOTS.get(setting)
    return provider is None or not provider_key_missing(provider)


def residency_places() -> list[Place]:
    """The places the settings name, as they are now, that keep or receive tenant data: the
    ClickHouse server (none in-process) and the analyst compute on the same data, the
    Postgres, the document bucket (the endpoint's host, or with AWS S3 its region), each
    extractor, every model endpoint that carries tenant content (`settings.model_endpoints`)
    a call may go to, the providers placed by a region or a fixed API (Bedrock and Vertex
    AI while they serve or their region is set, where a job's model may name them,
    Gemini's embedding API while it embeds, and Cohere's rerank API while its key is set
    and no gateway is required), and the trace destinations: the OTLP collector while
    spans are exported there, and Langfuse while it is configured. Each names the setting,
    environment variable or dashboard page that places it."""
    s = settings
    places: list[Place] = []
    if s.storage == "clickhouse":
        places.append(Place("store", "ch_host", "host", host_of(s.ch_host)))
        if s.ch_analyst_host:  # a second compute that runs statements on the same data
            places.append(Place("store", "ch_analyst_host", "host", host_of(s.ch_analyst_host)))
    if s.pg_dsn:
        places.append(Place("store", "pg_dsn", "host", dsn_host(s.pg_dsn)))
    # Named while objects may lie there: the bucket is required as long as any does.
    if s.document_s3_bucket and s.document_s3_endpoint_url:
        places.append(
            Place("store", "document_s3_endpoint_url", "host", host_of(s.document_s3_endpoint_url))
        )
    elif s.document_s3_bucket:
        places.append(Place("store", "document_s3_region", "region", s.document_s3_region))
    embedder = configured_provider(s.embedding_provider, s.embedding_model)
    endpoints = [
        ("document_extractor_url", s.document_extractor_url),
        *(
            (f"document_extractors_json[{k}]", url)
            for k, url in s.document_extractor_routes().items()
        ),
        *(
            (setting, url)
            for setting, url in s.model_endpoints()
            if _endpoint_sends(setting, embedder)
        ),
    ]
    places += [Place("provider", setting, "host", host_of(url)) for setting, url in endpoints]
    if "bedrock" in {s.llm_provider, s.assistant_provider, embedder} or s.bedrock_region:
        places.append(Place("provider", "bedrock_region", "region", s.bedrock_region))
    if s.vertex_location:  # every Vertex AI call needs it
        places.append(Place("provider", "vertex_location", "region", s.vertex_location))
    if embedder == "gemini":
        named = "embedding_provider" if s.embedding_provider else "embedding_model"
        places.append(Place("provider", named, "host", host_of(gemini.ORIGIN)))
    # `builtin:cohere`, which a namespace may pick, is refused while the gateway is required.
    if rerank_key("cohere") and not s.gateway_required():
        key_name = RERANK_KEY_NAMES["cohere"][0]
        places.append(Place("provider", key_name, "host", host_of(rerank.COHERE_ORIGIN)))
    # Spans name the org, namespace and user, and carry prompt and completion text where
    # capture is consented; the "ch" exporter writes them to the ClickHouse named above.
    if s.otel_enabled and s.otel_exporter != "ch" and s.otel_exporter_otlp_endpoint:
        endpoint = host_of(s.otel_exporter_otlp_endpoint)
        places.append(Place("telemetry", "otel_exporter_otlp_endpoint", "host", endpoint))
    # Configured, it is sent the spans, and the erasure saga deletes from it.
    if s.langfuse_url and s.langfuse_admin_token:
        places.append(Place("telemetry", "langfuse_url", "host", host_of(s.langfuse_url)))
    return places


class _Residency:
    """The deployment's residency statement, then the places its settings name that keep or
    receive tenant data (`residency_places`), the same in every pack of the deployment: it
    reads no org's rows."""

    name = "residency"

    async def estimate(self, org: str, window: Window) -> int:
        return ROW_BYTES["residency"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        rows = residency_rows(settings.deployment_residency_statement, residency_places())
        yield [project("residency", r) for r in rows]


READERS: Final[dict[str, SectionReader]] = {
    "audit": _Audit(),
    "reads_summary": _ReadsSummary(),
    "reads": _Reads(),
    "erasures": _Erasures(),
    "grants": _Grants(),
    "bots": _Bots(),
    "credentials": _Credentials(),
    "governance": _Governance(),
    "residency": _Residency(),
    "canaries": _Canaries(),
}
