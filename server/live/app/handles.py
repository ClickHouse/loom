"""Live handles: the stored rows of a live result cut to its reply budget, paged by the
principal set that stored them and by no one else, until they expire.

A handle id is `lh_<expiry in base 36>_<128 random bits>`. A read checks the expiry it
names first, so an expired id answers alike whether or not its rows are still kept, and
confirms nothing the id does not already say. Every other read requires the caller's
principal set (`LiveReach.principal`, from `auth.context.principal_of`) and checks
again, on each page served, what a call checks before it runs: the page's namespace,
then the operation's audience stored on it. Anything else answers exactly as an unknown id.

Rows are stored only once every live replica runs `HANDLES_MIGRATION`, so a build that
runs an erasure always knows the table; until then a cut answers with no `next`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, cast

from server.core import instances
from server.core.background import TaskSet
from server.core.ch_errors import error_code
from server.core.datetimes import as_aware_utc, utc_now
from server.core.diagnostics import codes_only
from server.core.errors import OverloadedError
from server.core.logging_config import request_id_var
from server.knowledge.app import field_masking
from server.live.api.models import HANDLE_ID_PATTERN
from server.live.app import registrations
from server.live.app.reach import LiveReach
from server.live.domain import digests, outcomes, receipts
from server.live.domain.jsonrows import normalise, row_text, table_of
from server.live.domain.model import SYSTEM_ACTOR, JsonValue, ResultTable
from server.live.domain.reduce import Plan, ReduceRefusal, Resolved, as_json, resolve, row_of
from server.live.store import handles as handles_store
from server.memory.app.provenance import label_actor, writer_actor
from server.memory.domain.provenance import source_class_for
from server.observability import audit, metrics
from server.settings import settings

log = logging.getLogger(__name__)

# schemas/migrations/318_live_handles.sql
HANDLES_MIGRATION: Final = 318
# not a setting: the row JSON of one stored page, at most; a longer row is a page alone
PAGE_BYTES: Final = 1024 * 1024
# not a setting: how long rows are kept past their expiry, the migration's TTL margin
EXPIRY_GRACE_S: Final = 900
# not a setting: the wait a page read whose reach could not be verified asks for
_REACH_RETRY_S: Final = 5
_ID: Final = re.compile(HANDLE_ID_PATTERN)
_DIGITS: Final = "0123456789abcdefghijklmnopqrstuvwxyz"
# The `live.reduce` audit writes, awaited through a shield.
_TASKS = TaskSet()


@dataclass(frozen=True, slots=True)
class HandleOwner:
    """Who stores a handle: the request's identity tuple and principal set."""

    agent: str
    user_id: str
    session_id: str
    # `LiveReach.principal`: the only principal a handle is read back by.
    principal: str
    source_class: str


def owner_of(
    reach: LiveReach, *, agent: str = "-", user_id: str = "-", session_id: str = "-"
) -> HandleOwner:
    """The owner of what a request stores, from the reach the request was served under:
    every caller of `store` builds its owner here, so a handle's principal is always the
    one `principal_of` gave, whatever it folds in."""
    return HandleOwner(
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        principal=reach.principal,
        source_class=source_class_for(default="external"),
    )


@dataclass(frozen=True, slots=True)
class HandleOrigin:
    """What made a handle's rows, stored beside them."""

    source_id: str = ""
    source_name: str = ""
    # <namespace>/<live source>/<operation>
    op_address: str = ""
    # The digest of the operation and its parameters, and of the parameters alone.
    digest: str = ""
    params_digest: str = ""
    # The operation's audience, checked again on every page read; () for none.
    audience: tuple[str, ...] = ()
    # The call that makes the result again: {op, params, fields?, max_rows?, format?,
    # reduce?}.
    call: Mapping[str, Any] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class HandleRef:
    handle_id: str
    expires_at: datetime
    # Every row of the result, or the proven lower bound when not `total_exact`.
    rows_total: int
    total_exact: bool
    # Bytes of row JSON stored.
    bytes: int


@dataclass(frozen=True, slots=True)
class HandlePageRead:
    """The rows of one page read, from `offset`."""

    columns: tuple[tuple[str, str], ...]
    rows: tuple[tuple[JsonValue, ...], ...] = field(repr=False)
    # The JSON length of each row (`jsonrows.row_text`).
    sizes: tuple[int, ...]
    offset: int
    # More rows are stored past these.
    more: bool
    # The process's bound on the live rows it holds ended the window short of `limit`.
    held_back: bool
    rows_total: int
    total_exact: bool
    op_address: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class HandleMissing:
    """No handle the caller may read: unknown, another caller's, or out of its reach."""


@dataclass(frozen=True, slots=True)
class HandleExpired:
    expired_at: datetime
    # The call that made it: only for the caller that stored it, still admitted to it,
    # while its rows are kept.
    call: Mapping[str, Any] | None = field(default=None, repr=False)


# What made rows that name no operation.
_NO_ORIGIN: Final = HandleOrigin()


@dataclass(frozen=True, slots=True)
class HandleRows:
    """One result to store as a handle: each namespace's rows filed under it. A bare
    column name is a String column, and a row may be a mapping by column name. `sizes` are
    the rows' measured JSON lengths in order (`ResultTable.sizes`), whose rows are already
    normalised; without them each row is normalised and measured as it is stored."""

    rows_by_namespace: Mapping[str, Sequence[Sequence[Any] | Mapping[str, Any]]] = field(repr=False)
    columns: Sequence[str | tuple[str, str]]
    origin: HandleOrigin = _NO_ORIGIN
    # Every row of the result, or the proven lower bound when not `total_exact`; the rows
    # stored when unset.
    rows_total: int | None = None
    total_exact: bool = True
    sizes: Sequence[int] | None = field(default=None, repr=False)


async def store(
    org: str,
    results: Sequence[HandleRows],
    *,
    owner: HandleOwner,
    ttl_s: float,
    until: datetime | None = None,
) -> list[HandleRef | None]:
    """Store each of `results` as a handle `owner` may page for the lower of `ttl_s` and
    `live_handle_ttl_s` seconds, and never past `until`, all their pages in one insert:
    one org read and one part a call. `live.query` calls it once for a request's cuts, and
    before that once for the results its reduce calls read. A result's ref is None with
    no row to store, when not every live replica runs `HANDLES_MIGRATION`, or when the
    org's unexpired handles, with the results stored before it, would pass
    `live_handle_max_bytes_per_org`.

    The bound is read once, then written: stores racing in one org may each pass it, so
    the org may hold what each concurrent store adds past it, which the next store's read
    counts."""
    refs: list[HandleRef | None] = [None] * len(results)
    if not await instances.fleet_at_cached(HANDLES_MIGRATION):
        for _ in results:
            metrics.record_live_handle_refusal(reason="fleet")
        return refs
    prepared = [await _prepared(r) for r in results]
    if not any(held for _, held, _ in prepared):
        return refs
    held_bytes = await handles_store.org_bytes(org)
    expires_at = utc_now() + timedelta(seconds=min(ttl_s, settings.live_handle_ttl_s))
    if until is not None:
        expires_at = min(expires_at, until)
    stamp = _b36(int(expires_at.timestamp()))
    owned = {
        "org": org,
        "agent": owner.agent,
        "user_id": owner.user_id,
        "session_id": owner.session_id,
        "actor": label_actor(),
        "source_class": owner.source_class,
        "principal": owner.principal,
        "expires_at": expires_at,
    }
    rows: list[dict[str, Any]] = []
    for i, (r, (typed, held, sizes)) in enumerate(zip(results, prepared, strict=True)):
        if not held:
            continue
        stored = stored_bytes(sizes)
        if held_bytes + stored > settings.live_handle_max_bytes_per_org:
            metrics.record_live_handle_refusal(reason="org_bytes")
            continue
        held_bytes += stored
        handle_id = f"lh_{stamp}_{secrets.token_hex(16)}"
        total = len(held) if r.rows_total is None else r.rows_total
        origin = r.origin
        common = {
            **owned,
            "handle_id": handle_id,
            "source_id": origin.source_id,
            "source_name": origin.source_name,
            "op_address": origin.op_address,
            "digest": origin.digest,
            "params_digest": origin.params_digest,
            "audience": json.dumps(list(origin.audience)) if origin.audience else "",
            "columns": json.dumps([list(c) for c in typed]),
            "rows_total": total,
            "total_exact": int(r.total_exact),
        }
        call = json.dumps(dict(origin.call)) if origin.call else ""
        rows.extend(await asyncio.to_thread(_paged, held, sizes, common, call))
        refs[i] = HandleRef(handle_id, expires_at, total, r.total_exact, stored)
    if rows:
        # The first handle's id, random, names this block alone.
        await handles_store.insert_pages(rows, rows[0]["handle_id"])
    return refs


def _b36(n: int) -> str:
    out = ""
    while True:
        n, digit = divmod(n, 36)
        out = _DIGITS[digit] + out
        if not n:
            return out


def stored_bytes(sizes: Sequence[int]) -> int:
    """The bytes rows of these JSON lengths take in a handle's pages: each row and the
    separator beside it."""
    return sum(sizes) + 2 * len(sizes)


async def _prepared(
    r: HandleRows,
) -> tuple[list[tuple[str, str]], list[tuple[str, Sequence[JsonValue]]], list[int]]:
    """A result's (name, type) columns, its rows as JSON values in column order beside
    their namespace, and each row's JSON length."""
    typed = _typed(r.columns)
    given = [(ns, row) for ns, rows in r.rows_by_namespace.items() for row in rows]
    if r.sizes is not None:
        return typed, cast(list[tuple[str, Sequence[JsonValue]]], given), list(r.sizes)
    held, sizes = await asyncio.to_thread(_measured, given, [n for n, _ in typed])
    return typed, held, sizes


def _typed(columns: Sequence[str | tuple[str, str]]) -> list[tuple[str, str]]:
    """Each column as (name, type), a bare name a String column."""
    return [(c, "String") if isinstance(c, str) else (str(c[0]), str(c[1])) for c in columns]


def _measured(
    held: list[tuple[str, Sequence[Any] | Mapping[str, Any]]], names: Sequence[str]
) -> tuple[list[tuple[str, Sequence[JsonValue]]], list[int]]:
    """Each row as JSON values in column order, and its JSON length."""
    out: list[tuple[str, Sequence[JsonValue]]] = []
    for ns, row in held:
        values = [row.get(n) for n in names] if isinstance(row, Mapping) else row
        out.append((ns, tuple(normalise(v) for v in values)))
    return out, [len(row_text(row)) for _, row in out]


def _paged(
    held: Sequence[tuple[str, Sequence[JsonValue]]],
    sizes: Sequence[int],
    common: Mapping[str, Any],
    call: str,
) -> list[dict[str, Any]]:
    """The page rows of a handle: whole rows of at most `PAGE_BYTES` of JSON each, one
    namespace a page, numbered in order across namespaces, the call on page 0 alone. One
    JSON write per page, its rows separated as `jsonrows.row_text` writes them."""
    out: list[dict[str, Any]] = []
    start = 0
    while start < len(held):
        ns = held[start][0]
        end, size = start + 1, sizes[start] + 2
        while end < len(held) and held[end][0] == ns and size + sizes[end] + 2 <= PAGE_BYTES:
            size += sizes[end] + 2
            end += 1
        out.append(
            {
                **common,
                "namespace": ns,
                "page": len(out),
                "call": "" if out else call,
                "rows": json.dumps([list(row) for _, row in held[start:end]]),
                "first_row": start,
                "row_count": end - start,
                # `[`, the rows with `, ` between them, and `]`.
                "bytes": size,
            }
        )
        start = end
    return out


async def read(
    org: str,
    handle_id: str,
    reach: LiveReach,
    *,
    offset: int,
    limit: int,
    reserve: Callable[[int], bool],
) -> HandlePageRead | HandleMissing | HandleExpired:
    """The rows `[offset, offset + limit)` of a handle, from Loom's store alone, masked
    for the caller's field classes as they are now (`_masked`). An id past the expiry it
    names answers `HandleExpired`, with the call that made it only for the caller that
    stored it, still admitted. Another principal set, or a page whose namespace or
    operation audience the caller is now outside, answers `HandleMissing`, exactly as an
    unknown id; a reach that cannot be verified raises `OverloadedError`. `reserve(n)`
    asks the process for the `n` bytes of a stored page before its rows are read
    (`broker.reserve_result_bytes`); the first page it refuses ends the window."""
    if (gone := await _unservable(org, handle_id, reach)) is not None:
        return gone
    # One row past the window says whether more are stored.
    stored = await handles_store.pages(org, handle_id, reach.principal, offset, offset + limit + 1)
    if not stored or stored[0]["page"] != 0:
        return HandleMissing()
    # A second guard: the statement already reads only the caller's rows.
    if any(p["principal"] != reach.principal for p in stored):
        return HandleMissing()
    if not await _admits_all(reach, {(p["namespace"], p["audience"]) for p in stored}):
        return HandleMissing()
    window = [p for p in stored if p["in_window"]]
    granted = 0
    while granted < len(window) and reserve(int(window[granted]["bytes"])):
        granted += 1
    held = window[:granted]
    texts: list[str] = []
    if held:
        texts = await handles_store.page_rows(
            org, handle_id, reach.principal, [int(p["page"]) for p in held]
        )
    if len(texts) != len(held):
        # Expired or erased since its pages were listed.
        return await _unservable(org, handle_id, reach) or HandleMissing()
    held_rows = [
        (int(p["first_row"]), text, str(p["namespace"]))
        for p, text in zip(held, texts, strict=True)
    ]
    page, filed = await asyncio.to_thread(
        _window, stored[0], held_rows, offset, limit, granted < len(window)
    )
    return await _masked(org, page, filed)


async def _masked(org: str, page: HandlePageRead, filed: Sequence[str]) -> HandlePageRead:
    """`page` with each row masked for the caller's field classes under the namespace it
    is filed under, `filed` (`field_masking.mask_handle_rows`): the call that stored the
    rows masked them for the classes held then, and a class revoked since is honoured. A
    masking that cannot be read refuses the page, as any masked read does."""
    rows = await field_masking.mask_handle_rows(org, page.columns, page.rows, filed)
    if rows is None:
        return page
    return replace(page, rows=rows, sizes=tuple(len(row_text(r)) for r in rows))


async def _unservable(
    org: str, handle_id: str, reach: LiveReach
) -> HandleMissing | HandleExpired | None:
    """What every read of a handle checks before its pages: an id Loom never made answers
    `HandleMissing`, and one past the expiry it names `HandleExpired`, with the call that
    made it only for the caller that stored it, still admitted, while its rows are kept.
    None: the id is unexpired."""
    m = _ID.fullmatch(handle_id)
    if m is None:
        return HandleMissing()
    try:
        expired_at = datetime.fromtimestamp(int(m[1], 36), UTC)
    except (OverflowError, ValueError, OSError):
        return HandleMissing()  # past any time Loom names: no id it made
    if expired_at > utc_now():
        return None
    head = await handles_store.head(org, handle_id, EXPIRY_GRACE_S)
    call = None
    if (
        head is not None
        and head["call"]
        and head["principal"] == reach.principal
        and await _admitted(reach, head["namespace"], head["audience"]) is True
    ):
        call = json.loads(head["call"])
    return HandleExpired(expired_at, call)


async def _admits_all(reach: LiveReach, scopes: Iterable[tuple[str, str]]) -> bool:
    """Whether the caller reads every (namespace, stored audience) of the pages it is
    served; a reach that cannot be verified raises `OverloadedError`."""
    for namespace, audience in sorted(scopes):
        admitted = await _admitted(reach, namespace, audience)
        if admitted is None:
            raise OverloadedError(
                "live reach could not be verified; retry",
                retry_after_s=_REACH_RETRY_S,
                reason="reach_unverified",
            )
        if not admitted:
            return False
    return True


async def _admitted(reach: LiveReach, namespace: str, audience: str) -> bool | None:
    """What a call checks before it runs, checked again for a stored page: the caller
    reads the page's namespace, then is in the operation audience stored on it ('' admits
    every reader)."""
    admitted = await reach.admits(namespace)
    if admitted is not True:
        return admitted
    return await reach.audience_admits(namespace, _audience(audience))


def _audience(stored: str) -> tuple[str, ...]:
    """An operation audience as a page stores it: JSON, '' for none."""
    return tuple(json.loads(stored)) if stored else ()


def _window(
    head: Mapping[str, Any],
    pages: Sequence[tuple[int, str, str]],
    offset: int,
    limit: int,
    refused: bool,
) -> tuple[HandlePageRead, tuple[str, ...]]:
    """The rows from `offset` of `pages` (each page's first row, its row JSON and the
    namespace it is filed under), at most `limit`, under the header of page 0, `head`, and
    whether more follow, with the namespace each row is filed under; `refused`: the pages
    past these were not read."""
    end = offset + limit + 1
    rows: list[tuple[JsonValue, ...]] = []
    filed: list[str] = []
    for first, text, namespace in pages:
        taken = json.loads(text)[max(0, offset - first) : end - first]
        rows.extend(tuple(r) for r in taken)
        filed.extend([namespace] * len(taken))
    kept = tuple(rows[:limit])
    page = HandlePageRead(
        columns=tuple((str(name), str(kind)) for name, kind in json.loads(head["page_columns"])),
        rows=kept,
        sizes=tuple(len(row_text(row)) for row in kept),
        offset=offset,
        more=refused or len(rows) > limit,
        held_back=refused and len(kept) < limit,
        rows_total=int(head["rows_total"]),
        total_exact=bool(head["total_exact"]),
        op_address=str(head["op_address"]),
        expires_at=head["expires_at"],
    )
    return page, tuple(filed[:limit])


# ---- reductions


@dataclass(frozen=True, slots=True)
class HandleMeta:
    """A handle as a reduction reads it: page 0's header and every namespace and
    operation audience its pages are filed under, with no row."""

    handle_id: str
    columns: tuple[tuple[str, str], ...]
    # Every row of the result, or the proven lower bound when not `total_exact`.
    rows_total: int
    total_exact: bool
    # The rows its pages hold, and the bytes of their JSON.
    rows_held: int
    bytes: int
    expires_at: datetime
    # Each namespace the pages are filed under, with the operation audience stored on them.
    scopes: tuple[tuple[str, tuple[str, ...]], ...]
    # What made the rows, the call that makes them again included; its audience is the
    # pages' one when they share it.
    origin: HandleOrigin

    @property
    def namespaces(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(ns for ns, _ in self.scopes))

    @classmethod
    def of(cls, ref: HandleRef, result: HandleRows) -> HandleMeta:
        """The handle `store` just wrote for `result`, read from what it was given."""
        audience = result.origin.audience
        return cls(
            handle_id=ref.handle_id,
            columns=tuple(_typed(result.columns)),
            rows_total=ref.rows_total,
            total_exact=ref.total_exact,
            rows_held=sum(len(rows) for rows in result.rows_by_namespace.values()),
            bytes=ref.bytes,
            expires_at=ref.expires_at,
            scopes=tuple((ns, audience) for ns, rows in result.rows_by_namespace.items() if rows),
            origin=result.origin,
        )


@dataclass(frozen=True, slots=True)
class ReduceAnswer:
    """A reduction's groups, over every stored row of its handle."""

    # The groups in the plan's order, at most its limit: each row its group keys, then
    # its aggregates. Its total is exact unless more groups exist.
    table: ResultTable
    # The digest of the plan as the wire writes it, defaults filled in.
    plan_digest: str
    # The receipt digest of the groups, under the address `handle:<id>`.
    receipt_digest: str

    @property
    def truncated(self) -> bool:
        """More groups exist than the plan's limit."""
        return not self.table.total_exact


@dataclass(frozen=True, slots=True)
class ReduceStopped:
    """A reduction a bound stopped: the request's time or the bytes of its result, which
    bound its statement, or the process's bound on the live rows it holds, which refused
    its groups."""

    reason: Literal["deadline", "bytes", "budget"]


def receipt_op(handle_id: str) -> str:
    """The address a reduction's receipt names: the handle it reduced."""
    return f"handle:{handle_id}"


async def meta(
    org: str, handle_id: str, reach: LiveReach
) -> HandleMeta | HandleMissing | HandleExpired:
    """A handle's header and scopes, from Loom's store alone, under the checks of a page
    read: an expired id answers `HandleExpired`; another principal set, a page whose
    namespace or operation audience the caller is now outside, or pages that disagree on
    their columns answer `HandleMissing`, exactly as an unknown id; a reach that cannot be
    verified raises `OverloadedError`. Every page is checked, not only a window."""
    if (gone := await _unservable(org, handle_id, reach)) is not None:
        return gone
    lines = await handles_store.meta_rows(org, handle_id, reach.principal)
    head = next((line for line in lines if line["first_page"] == 0), None)
    if head is None or any(line["shapes"] != 1 for line in lines):
        return HandleMissing()
    if len({line["line_columns"] for line in lines}) != 1:
        return HandleMissing()
    if not await _admits_all(reach, {(line["namespace"], line["audience"]) for line in lines}):
        return HandleMissing()
    return HandleMeta(
        handle_id=handle_id,
        columns=tuple((str(n), str(t)) for n, t in json.loads(head["line_columns"])),
        rows_total=int(head["head_total"]),
        total_exact=bool(head["head_exact"]),
        rows_held=max(int(line["end_row"]) for line in lines),
        bytes=sum(int(line["held_bytes"]) for line in lines),
        expires_at=as_aware_utc(head["head_expires_at"]),
        scopes=tuple((str(line["namespace"]), _audience(line["audience"])) for line in lines),
        origin=HandleOrigin(
            source_id=str(head["head_source_id"]),
            source_name=str(head["head_source_name"]),
            op_address=str(head["head_op"]),
            digest=str(head["head_digest"]),
            audience=_audience(head["audience"]),
            call=json.loads(head["head_call"]) if head["head_call"] else None,
        ),
    )


async def reduce(
    org: str,
    m: HandleMeta,
    reach: LiveReach,
    plan: Plan,
    *,
    deadline: float,
    reserve: Callable[[int], bool],
) -> ReduceAnswer | ReduceRefusal | ReduceStopped | HandleMissing | HandleExpired:
    """`plan` over every stored row of the handle `m`, as one grouped statement in Loom's
    store: nothing reaches the upstream. The statement stops at the request's `deadline`
    (a `time.monotonic()` instant) or the live source's `max_execution_s`, whichever comes
    first, at least a second, and at `live_result_max_bytes` of result. A page expired or
    erased since `m` was read answers as a page read does. `reserve(n)` asks the process
    for the `n` bytes of the groups read (`broker.reserve_result_bytes`, or a hold past the
    bound for groups that stand for rows the request holds already); a refusal drops them.
    One `live.reduce` audit row per namespace of the pages names the handle, the digests
    and the counts, never a value."""
    resolved = resolve(plan, m.columns)
    if isinstance(resolved, ReduceRefusal):
        return resolved
    started = time.monotonic()
    limits = await registrations.limits_for(org, m.namespaces[0], m.origin.source_name)
    seconds = min(deadline - started, limits.max_execution_s)
    try:
        raw, rows_in = await handles_store.reduce_rows(
            resolved,
            org=org,
            namespaces=m.namespaces,
            handle_id=m.handle_id,
            principal=reach.principal,
            max_execution_s=max(1, math.floor(seconds)),
            max_bytes=settings.live_result_max_bytes,
        )
    except Exception as e:  # 159 and 396 stop the reduction; any other store error re-raises
        code = error_code(e)
        if code == outcomes.TIMEOUT_EXCEEDED:
            return ReduceStopped("deadline")
        if code == outcomes.TOO_MANY_ROWS_OR_BYTES:
            return ReduceStopped("bytes")
        raise
    if rows_in < m.rows_held:
        # Expired or erased since its pages were listed.
        return await _unservable(org, m.handle_id, reach) or HandleMissing()
    table = await asyncio.to_thread(_groups, resolved, raw)
    if (held := sum(table.sizes)) and not reserve(held):
        return ReduceStopped("budget")
    plan_digest = digests.params_digest(as_json(plan))
    receipt = receipts.result_digest_of(
        receipt_op(m.handle_id), plan_digest, table.columns, table.rows_sha256
    )
    answer = ReduceAnswer(table, plan_digest, receipt)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.debug(
        "live reduce %s plan %s: %d groups in %d ms",
        m.handle_id,
        plan_digest[:12],
        len(table.rows),
        elapsed_ms,
    )
    await asyncio.shield(_TASKS.spawn(_audited(org, m, answer, rows_in), name="live.reduce.audit"))
    return answer


def _groups(resolved: Resolved, raw: Sequence[Sequence[Any]]) -> ResultTable:
    """The statement's rows as the group table, at most the plan's limit: a row past it
    makes the total a lower bound, so a handle of the groups says more exist."""
    rows = tuple(row_of(resolved, r) for r in raw[: resolved.limit])
    return table_of(resolved.columns, rows, exact=len(raw) <= resolved.limit)


async def _audited(org: str, m: HandleMeta, answer: ReduceAnswer, rows_in: int) -> None:
    """The reduction's `live.reduce` row in each namespace its pages are filed under: ids,
    digests and counts, `rows_in` the stored rows the statement reduced. Under private
    work only the fields that name what was reduced: the counts say what a person's own
    account answered. Pages filed under several namespaces also leave only those, since
    their counts mix rows a reader of one namespace may not read."""
    subject: dict[str, Any] = {
        "handle_id": m.handle_id,
        "op_address": m.origin.op_address,
        "plan_digest": answer.plan_digest,
    }
    if codes_only():
        subject["private"] = True
    elif len(m.namespaces) == 1:
        subject.update(
            receipt_digest=answer.receipt_digest,
            rows_in=rows_in,
            groups=len(answer.table.rows),
            truncated=answer.truncated,
        )
    actor = writer_actor(SYSTEM_ACTOR)
    request_id = request_id_var.get() or ""
    await asyncio.gather(
        *(
            audit.emit_many(
                "live.reduce",
                org=org,
                namespace=ns,
                actor=actor,
                subjects=[dict(subject)],
                request_id=request_id,
                wait=False,
            )
            for ns in m.namespaces
        )
    )
