"""A decision key's state as the system reads it, and what a reader or a writer may know of
each decision.

`key_states` is the one read of a key's state (live, how it left, its successor, its
digests, its version ordinal, a fingerprint of the versions read): the system's view,
never served as is. `reader_view` answers what the current caller may read of each
decision, `reader_states` the state of each over the rows that caller reads,
`resolve_refs` how a write links each reference for its writer, and
`namespace_hints` where else a bare key holds a live decision the caller reads.
`changed_since` and `lapsed_since` read the decision keys of a namespace that changed or
lapsed since a cursor. The knowledge plane reaches the memory store's decision state only
through this module.

Liveness and departures follow the upstream rule (`server.memory.domain.upstream`): a
row is live while standing and neither ended nor expired, and under the Postgres
authority a head the history does not hold yet counts as live (`lagging`). Records and
their history are read from ClickHouse under both authorities.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import time
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from typing import Any, Final, Literal, NamedTuple, cast

from server.auth.authz import row_in_scope
from server.auth.fail_closed import keeping_unverified, noting_unverified_private
from server.core import request_work, rmt_carry
from server.core.background import bounded_gather, gather_or_cancel
from server.core.datetimes import as_aware_utc, to_naive_utc, utc_now
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.logging_config import log_value
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.app import decisions as svc
from server.memory.app import upstream
from server.memory.app.id_namespace import apart_blocks, apart_read
from server.memory.app.log_once import LogOnce
from server.memory.domain.decision_digest import claims_digest, outcome_digest
from server.memory.domain.decision_schema import Stage, is_decision_key
from server.memory.domain.upstream import (
    NO_UNTIL,
    Change,
    ChangeCursor,
    DecisionChanges,
    DecisionLapses,
    Edge,
    LapseCursor,
    SameClaims,
    Version,
    alive,
    changes,
)
from server.memory.store import records, upstream_reads
from server.memory.store.past_time import KeyId
from server.memory.store.records import DecisionRecord, RecordHistory, ScopedRow
from server.operations.base import Role

log = logging.getLogger(__name__)

Ref = tuple[str, str]  # (namespace, decision key)
Departure = Literal["superseded", "retired", "expired"]
KeyStage = Stage | Literal[""]  # '' with no current record

FINGERPRINT_HEX: Final = 16  # not a setting: hex of a key's version fingerprint
ELSEWHERE_MAX: Final = 3  # not a setting: the other namespaces a bare key's hint names
# not a setting: the holders a hint walks per key, in name order; past them it names none
_HINT_HOLDERS_MAX: Final = 100
# not a setting: the keys a hint checks concurrently, and the holders of each, 16 checks at
# once in all, as `authz.REACH_CHECKS_AT_ONCE` bounds one request's reach checks
_HINT_KEYS_AT_ONCE: Final = 4
_HINT_HOLDERS_AT_ONCE: Final = 4  # not a setting: the holders of each key, as above
# The names the hint passes of a request keep their copies of its memos under: the lookups
# and the namespaces named, and apart from them the walk of the holders.
_HINTS: Final = "decision_targets.hints"
_HINT_WALK: Final = "decision_targets.hint_walk"
# not a setting: how long a hint pass's walk of holders runs, and under a source's claim
# how long before the claim's block ends it stops, for what its write does there after it
_HINT_WALK_S: Final = 5.0
_HINT_CLAIM_RESERVE_S: Final = 6.0  # not a setting: the reserve before a claim ends
# not a setting: the holders one log line of a hint pass's failed checks and reads names
_UNREAD_NAMED: Final = 5
# Each (org, holder, error) of a failed check or read in a hint's walk that a line named:
# no line names it again that day.
_UNREAD_LOGGED = LogOnce()


@dataclass(frozen=True, slots=True)
class KeyState:
    """One decision key as read over the rows of a scope (`key_states`, the whole namespace
    by default): never served as is. `live`, `team_live`, `last_user_id`, `lagging`,
    `departure`, `successor_key`, a departure's `changed_at` and the versions
    `fingerprint` covers follow the scope. `exists` (through the history), `stage`,
    `ordinal`, `claims`, `outcome`, `success`, a key's `changed_at` with no departure and
    the record part of `fingerprint` come from the key's records, which no user's scope
    bounds."""

    key: str
    exists: bool  # the history holds a version of the key (False: erased or never written)
    live: bool  # a decision row is live at the key now (Postgres heads count)
    stage: KeyStage  # of the current record
    # The highest `revision` a record of the key stores, else the record ids written at it.
    ordinal: int
    claims: str  # 32 hex claims digest of the current record; '' with none
    outcome: str  # 32 hex outcome digest of the current record; '' with none
    success: bool | None  # the current record's `success`
    team_live: bool  # a live row has user_id '-'
    # The user_id of the newest live row, a lagging Postgres head included; with none live,
    # that of the key's newest row, live or not; '' when the key holds no row.
    last_user_id: str
    departure: Departure | None  # not live: how the last live row left; None otherwise
    # The departure time, else the current record's created_at, else the last record's;
    # naive UTC.
    changed_at: datetime | None
    successor_key: str  # superseded: the successor row's key in the same namespace; ''
    lagging: bool  # Postgres: a head ClickHouse's history does not hold yet
    fingerprint: str  # 16 hex over the versions this state was computed from

    @property
    def digest(self) -> str:
        """The 64-hex `target_sha256` of a rests_on edge."""
        return self.claims + self.outcome


@dataclass(frozen=True, slots=True)
class ReaderView:
    """What the current reader may know of one decision: nothing when not readable."""

    readable: bool
    scenario: str = ""
    outcome: str = ""
    realized_outcome: str = ""
    success: bool | None = None
    stage: KeyStage = ""
    # The actor (`memory.actor`) of the newest version among the key's decision rows in
    # the reader's scope: who last wrote the decision the reader sees. '' unless readable.
    writer: str = ""


@dataclass(frozen=True, slots=True)
class Resolution:
    """One reference as a write resolves it for its writer."""

    code: Literal["linkable", "unknown", "not_live", "own_namespace_only"]
    state: KeyState | None = None  # linkable and not_live: the key's state
    # unknown bare key: other namespaces the writer reads that hold a live decision at it
    elsewhere: tuple[str, ...] = ()


_UNREADABLE: Final = ReaderView(False)
_UNKNOWN: Final = Resolution("unknown")


class _KeyRead(NamedTuple):
    """One key of a read: its state, and the identities holding a row at it (live or
    not) and a live row, a lagging Postgres head counted as both."""

    state: KeyState
    held: frozenset[KeyId]
    live: frozenset[KeyId]


async def key_states(
    org: str,
    namespace: str,
    keys: Iterable[str],
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    now: datetime | None = None,
) -> dict[str, KeyState]:
    """Each decision key of `keys` (others are dropped) as the system reads it. Four
    reads in two rounds: the version ladder with the Postgres heads (`upstream.read_keys`),
    the record history and the active records together; then the successors' keys.

    `now` may be naive or aware UTC. Every time a `KeyState` carries is naive UTC, as
    ClickHouse answers, so a caller compares it with `naive_utc_now()`."""
    found = await _read(org, namespace, keys, scope=scope, now=now)
    return {k: r.state for k, r in found.items()}


async def _read(
    org: str,
    namespace: str,
    keys: Iterable[str],
    *,
    scope: ReadFilters,
    now: datetime | None,
    successors: bool = True,
) -> dict[str, _KeyRead]:
    """Each key's state and the identities holding a row at it; with `successors` False,
    no superseded key's successor is looked up and every state names none."""
    wanted = sorted({k for k in keys if is_decision_key(k)})
    if not wanted:
        return {}
    at = as_aware_utc(now) if now is not None else utc_now()
    read, history, active = cast(
        tuple[upstream.KeysRead, dict[str, RecordHistory], list[DecisionRecord]],
        await gather_or_cancel(
            upstream.read_keys(org, namespace, wanted, scope=scope),
            records.decision_record_history(org, namespace, wanted),
            records.active_decision_records(org, namespace, wanted),
        ),
    )
    # Grouped once: a scan of the whole read per key would cost the square of the keys.
    lagging: dict[str, set[KeyId]] = {}
    for i in upstream.lagging_ids(read.versions, read.heads):
        lagging.setdefault(i[3], set()).add(i)
    heads: dict[str, list[tuple[KeyId, int]]] = {}
    for (_name, i), (_memory_id, version) in read.heads.items():
        heads.setdefault(i[3], []).append((i, version))
    current = _current(active)
    rows = {k: upstream.key_rows(read, k, now=at) for k in wanted}
    live = {k: _live_ids(rows[k], lagging.get(k, set()), at) for k in wanted}
    left = {k: _departure(k, rows[k], at) if not live[k] else None for k in wanted}
    # A superseded key's successor row, by id: its key is read in the same namespace.
    via = {k: c.successor_id for k, c in left.items() if c and c.kind == "superseded"}
    ids = sorted({i for i in via.values() if i}) if successors else []
    succ = await upstream_reads.keys_of_ids(org, namespace, ids, scope=scope) if ids else {}
    out: dict[str, _KeyRead] = {}
    for k in wanted:
        state = _state(
            k,
            rows[k],
            live[k],
            history.get(k),
            current.get(k),
            left[k],
            successor=succ.get(via.get(k, ""), ""),
            lagging=[(v, i[1]) for i, v in heads.get(k, []) if i in lagging.get(k, ())],
            fingerprint=_fingerprint(read.versions.get(k, []), heads.get(k, []), history.get(k)),
            now=at,
        )
        held = {vs[-1].identity for vs in rows[k].values()} | lagging.get(k, set())
        out[k] = _KeyRead(state, frozenset(held), frozenset(live[k]))
    return out


def _current(active: Sequence[DecisionRecord]) -> dict[str, DecisionRecord]:
    """Each key's newest active record, by (created_at, record_id)."""
    out: dict[str, DecisionRecord] = {}
    for rec in sorted(active, key=lambda r: (r.created_at, r.record_id)):
        out[rec.memory_key] = rec
    return out


def _live_ids(rows: Mapping[str, list[Version]], lagging: set[KeyId], now: datetime) -> set[KeyId]:
    """The identities live at a key: a row whose newest state is alive, or a Postgres head
    the history does not hold yet (`upstream.live_identities`, over one key's rows)."""
    return {vs[-1].identity for vs in rows.values() if alive(vs[-1], now)} | lagging


def _departure(key: str, rows: Mapping[str, list[Version]], now: datetime) -> Change | None:
    """How the key's last live row left, None when none ever was: the upstream rule's
    changes (`changes`) from the last instant a row was live."""
    t = max((v.at for vs in rows.values() for v in vs if alive(v, v.at)), default=None)
    if t is None:
        return None
    edge = Edge(from_key="", to_key=key, relation="rests_on", written_at=t)
    found = changes(edge, t, rows, SameClaims(), now) or []
    return max((c for c in found if c.kind != "revised"), key=lambda c: c.changed_at, default=None)


def _state(
    key: str,
    rows: Mapping[str, list[Version]],
    live: set[KeyId],
    history: RecordHistory | None,
    current: DecisionRecord | None,
    left: Change | None,
    *,
    successor: str,
    lagging: Sequence[tuple[int, str]],
    fingerprint: str,
    now: datetime,
) -> KeyState:
    """`lagging` holds the (version, user_id) of each Postgres head of the key the history
    does not hold yet."""
    newest = [vs[-1] for vs in rows.values()]
    live_users = [(v.version, v.user_id) for v in newest if alive(v, now)] + [*lagging]
    latest = max(((v.version, v.user_id) for v in newest), default=(0, ""))
    raw = current.record_json if current else (history.newest_json if history else "")
    rec = svc.parse_record_json(raw) if raw else None
    success = rec.get("success") if rec is not None else None
    if left is not None:
        changed_at: datetime | None = left.changed_at
    else:
        changed_at = current.created_at if current else (history.newest_at if history else None)
    return KeyState(
        key=key,
        exists=bool(rows) or bool(live) or history is not None,
        live=bool(live),
        stage=svc.stage_of(current.proposed, rec or {}) if current else "",
        ordinal=history.ordinal if history else 0,
        claims=claims_digest(rec) if rec is not None else "",
        outcome=outcome_digest(rec) if rec is not None else "",
        success=success if isinstance(success, bool) else None,
        team_live=any(i[1] == "-" for i in live),
        last_user_id=max(live_users, default=latest)[1],
        departure=cast(Departure, left.kind) if left is not None else None,
        changed_at=to_naive_utc(changed_at),
        successor_key=successor if is_decision_key(successor) else "",
        lagging=bool(lagging),
        fingerprint=fingerprint,
    )


def _fingerprint(
    versions: Sequence[Version], heads: Sequence[tuple[KeyId, int]], history: RecordHistory | None
) -> str:
    """16 hex over what a key's state was computed from: every ladder version of the key
    (row id and version), its Postgres heads' versions, the record ordinal and the newest
    record version. A version that reaches ClickHouse after a newer one of the key (its
    stamp drawn before an embedder call, a scan or a Postgres publication) changes it,
    though the newest version does not move."""
    seen = (
        sorted((v.memory_id, v.version) for v in versions),
        sorted((i[:3], version) for i, version in heads),
        (history.ordinal, history.newest_version) if history else (0, 0),
    )
    return hashlib.sha256(repr(seen).encode()).hexdigest()[:FINGERPRINT_HEX]


async def reader_view(
    org: str, refs: Iterable[Ref], *, scope: ReadFilters | None = None
) -> dict[Ref, ReaderView]:
    """What the current caller may know of each decision: readable when it holds VIEWER on
    the namespace (`row_in_scope`, an unverifiable grant counting as none and noted) and a
    decision row at the key, live or not, lies in its read scope (`scope`, else the
    request's; a scope that does not resolve reads nothing). The text served is the key's
    active record the reader is served, else, when the key holds no active record, its
    last record, and only when the identity that wrote it is in the read scope too: a
    key's one active record may be another identity's than the row the reader holds, and
    no older text is served in its place. One read round per namespace, the namespaces
    concurrently; the records are read whoever wrote them, so a narrowed reader's figures
    follow other users' records, which its request holds back as the transports admit it
    (`gates.read_scope`).

    Each readable view goes to the run's record beside the reply's own rows (`_note`): a
    reply that serves a decision of another namespace, or one stored in a derived shadow,
    takes that namespace and the label of what it serves, whatever rows of its own it noted,
    the label of an active record's writer's row at the key included, whatever that row's
    type, when the reader's label scope admits the row. An unreadable view notes nothing. A
    readable view its caller reads is noted whether or not the reply serves it, as a page
    reads the successor a decision part names beside the part's own decision or a confirm
    reads the views it is judged by, which over-records the run's record and never
    under-records it."""
    wanted = list(dict.fromkeys(refs))
    reader = _caller_scope(scope)
    if reader is None:
        return dict.fromkeys(wanted, _UNREADABLE)
    found: dict[Ref, ReaderView] = {}
    for part in await gather_or_cancel(
        *(_namespace_view(org, ns, keys, reader) for ns, keys in _by_namespace(wanted).items())
    ):
        found.update(part)
    return {r: found.get(r, _UNREADABLE) for r in wanted}


async def reader_states(org: str, refs: Iterable[Ref]) -> dict[Ref, KeyState]:
    """The state of each decision of `refs` over the rows the current caller reads, as
    `reader_view` reads them: in a namespace it holds VIEWER on (`row_in_scope`), the rows
    of the request's read scope that its label scope admits (`key_states`). Those rows
    decide `live`, `team_live`, `last_user_id`, `lagging`, `departure`, a departure's
    `changed_at`, `successor_key` and the versions `fingerprint` covers, so how a decision
    left and its successor are the caller's own, whatever rows outside its scope hold the
    key. The record fields (`KeyState`) are read whoever wrote the record: a caller serves
    none of them. A scope that does not resolve, or a namespace without the grant, reads
    nothing. The namespaces concurrently; a narrowed reader's request holds its store
    figures back, as `reader_view`'s does."""
    reader = _caller_scope(None)
    if reader is None:
        return {}

    async def states(ns: str, keys: list[str]) -> dict[Ref, KeyState]:
        if not await _views(org, ns):
            return {}
        return {(ns, k): s for k, s in (await key_states(org, ns, keys, scope=reader)).items()}

    found: dict[Ref, KeyState] = {}
    for part in await gather_or_cancel(
        *(states(ns, keys) for ns, keys in _by_namespace(dict.fromkeys(refs)).items())
    ):
        found.update(part)
    return found


async def _views(org: str, namespace: str) -> bool:
    """Whether the caller holds VIEWER on `namespace` (`row_in_scope`). A grant that could
    not be verified counts as none and marks the answer the server's, whatever private work
    the read runs in, as a page's marks read does under a plan that binds a mirror
    (`fail_closed.keeping_unverified`)."""
    with keeping_unverified():
        return await row_in_scope(org, namespace, Role.VIEWER)


async def _namespace_view(
    org: str, namespace: str, keys: list[str], scope: ReadFilters
) -> dict[Ref, ReaderView]:
    if not await _views(org, namespace):
        return {}
    rows, active, history = cast(
        tuple[dict[str, list[ScopedRow]], list[DecisionRecord], dict[str, RecordHistory]],
        await gather_or_cancel(
            records.decision_rows_in_scope(org, namespace, keys, scope=scope, labelled=True),
            records.active_decision_records(org, namespace, keys, writer_labels=True),
            records.decision_record_history(org, namespace, keys),
        ),
    )
    current = _current(active)
    found: dict[Ref, ReaderView] = {}
    for k in keys:
        if k not in rows:
            continue
        record = _served_record(current.get(k), history.get(k))
        found[(namespace, k)] = view = _view(rows[k], record, scope)
        if view.readable:
            _note(rows[k], record)
    return found


def _view(
    rows: Sequence[ScopedRow],
    record: DecisionRecord | RecordHistory | None,
    scope: ReadFilters,
) -> ReaderView:
    """A key with a row in the reader's scope, as that reader sees it, with the text of
    `record`, the record `_served_record` chose (None: no text)."""
    writer = max(rows, key=lambda r: r.version).actor
    if isinstance(record, DecisionRecord):
        raw, (_agent, user_id, session_id) = record.record_json, record.identity
    elif record is not None:
        raw, user_id, session_id = (
            record.newest_json,
            record.newest_user_id,
            record.newest_session_id,
        )
    else:  # no record was written, or the reader is served none of the active ones
        return ReaderView(True, writer=writer)
    if not row_in_read_scope(scope, user_id, session_id):
        return _UNREADABLE
    rec = svc.parse_record_json(raw)
    success = rec.get("success")
    return ReaderView(
        True,
        scenario=str(rec.get("scenario") or ""),
        outcome=str(rec.get("outcome") or ""),
        realized_outcome=str(rec.get("realized_outcome") or ""),
        success=success if isinstance(success, bool) else None,
        stage=svc.stage_of(record.proposed, rec) if isinstance(record, DecisionRecord) else "",
        writer=writer,
    )


def _served_record(
    current: DecisionRecord | None, history: RecordHistory | None
) -> DecisionRecord | RecordHistory | None:
    """The record whose text a view serves, and which the run's record takes of it: the
    active record the reader is served, else the key's last record when the key holds no
    active one. Within one namespace, an active record the reader's read left out (its own
    label, or its writer's row, `record_writers.writer_hidden`) is the history's newest
    too, so the key serves no text rather than an older record's. None for neither."""
    if current is not None:
        return current
    return history if history is not None and not history.newest_active else None


def _note(rows: Sequence[ScopedRow], record: DecisionRecord | RecordHistory | None) -> None:
    """Note on the run's record what a readable view rests on, beside the rows the reply
    notes (`request_work.note_served_aside`), each with its label columns: the rows in the
    reader's scope that make the key readable and name its last writer, the record whose
    text it serves (`_served_record`), if any, and for an active record its writer's row
    at the key when the reader's label scope admits it (`DecisionRecord.writer_label`):
    the row the record was judged by under a scope that narrows, which `rows` do not hold
    once it was rewritten under another type."""
    for r in rows:
        request_work.note_served_aside(
            r.namespace, label_set_id=r.label_set_id, reach_removed=r.reach_removed
        )
    if record is None:
        return
    request_work.note_served_aside(
        record.namespace, label_set_id=record.label_set_id, reach_removed=record.reach_removed
    )
    if isinstance(record, DecisionRecord) and record.writer_label is not None:
        set_id, removed = record.writer_label
        request_work.note_served_aside(record.namespace, label_set_id=set_id, reach_removed=removed)


async def resolve_refs(
    org: str,
    refs: Iterable[Ref],
    *,
    home_ns: str,
    may_read_ns: Callable[[str], Awaitable[bool]] | None,
    bare: Collection[Ref] = (),
    scope: ReadFilters | None = None,
) -> dict[Ref, Resolution]:
    """How a write links each reference, for its writer.

    `may_read_ns` None is a write no request makes (the repository mirror, a source sync,
    the reconcile pass): a reference outside `home_ns` is `own_namespace_only`, one inside
    is judged with the whole namespace in scope. Otherwise `may_read_ns(ns)` False (no
    grant, or one that could not be verified) makes every reference there `unknown`, and
    the writer's read scope (`scope`, else the request's; one that does not resolve makes
    every reference `unknown`) decides the rest, over the rows the key's state was read
    from:

    - a live decision row in scope at the key: `linkable`, with the key's `KeyState`;
    - a decision row in scope and none of them live: `not_live`, with the key's state
      over the writer's rows, so how it left and its successor are the writer's own;
    - else `unknown`; for a ref in `bare` (written without a namespace), `elsewhere`
      names up to `ELSEWHERE_MAX` other namespaces the writer reads that hold a live
      decision at the key in scope (`namespace_hints`)."""
    wanted = list(dict.fromkeys(refs))
    writer = WHOLE_NAMESPACE if may_read_ns is None else _caller_scope(scope)
    if writer is None:
        return dict.fromkeys(wanted, _UNKNOWN)

    async def judged(ns: str, keys: list[str]) -> dict[Ref, Resolution]:
        if may_read_ns is None and ns != home_ns:
            return dict.fromkeys(((ns, k) for k in keys), Resolution("own_namespace_only"))
        if may_read_ns is not None and not await may_read_ns(ns):
            return {}
        return await _resolve_in(org, ns, keys, writer)

    found: dict[Ref, Resolution] = {}
    for part in await gather_or_cancel(
        *(judged(ns, ks) for ns, ks in _by_namespace(wanted).items())
    ):
        found.update(part)
    out = {r: found.get(r, _UNKNOWN) for r in wanted}
    hinted = [r for r in wanted if r in bare and out[r].code == "unknown"]
    if hinted and may_read_ns is not None:
        hints = await namespace_hints(
            org, [k for _, k in hinted], home_ns=home_ns, may_read_ns=may_read_ns, scope=writer
        )
        out.update({r: replace(out[r], elsewhere=hints.get(r[1], ())) for r in hinted})
    return out


async def _resolve_in(
    org: str, namespace: str, keys: list[str], scope: ReadFilters
) -> dict[Ref, Resolution]:
    """`resolve_refs` inside one readable namespace: the writer's rows are those of the
    key-state read that lie in `scope`, so liveness is the upstream rule's in both
    authorities. A key whose writer's rows all left takes its state over those rows alone
    (`key_states` under `scope`), as a reader's is read (`reader_states`): how it left and
    its successor are the writer's, whatever rows outside its scope hold the key. Under a
    narrowed scope the namespace's read looks up no successor, which no answer takes. It
    reads every user's rows at the keys, so the ladder's rows and bytes, its state
    statement and the moves read follow rows the writer does not read: a narrowed writer's
    request holds its store figures back as the transports admit it (`gates.read_scope`).
    Its result decides the answer and the stored state of a linked key, so it runs as
    counted work, not private work, which would also hide the request's bag from what the
    read notes there."""
    found = await _read(
        org, namespace, keys, scope=WHOLE_NAMESPACE, now=None, successors=not scope.narrowed
    )

    def in_scope(ids: Iterable[KeyId]) -> bool:
        return any(row_in_read_scope(scope, i[1], i[2]) for i in ids)

    out: dict[Ref, Resolution] = {}
    gone: list[str] = []
    for k, r in found.items():
        if in_scope(r.live):
            out[(namespace, k)] = Resolution("linkable", r.state)
        elif in_scope(r.held):
            gone.append(k)
    if gone and scope.narrowed:
        left = await key_states(org, namespace, gone, scope=scope)
    else:
        left = {k: found[k].state for k in gone}
    return out | {(namespace, k): Resolution("not_live", left[k]) for k in gone}


async def namespace_hints(
    org: str,
    keys: Iterable[str],
    *,
    home_ns: str,
    may_read_ns: Callable[[str], Awaitable[bool]],
    scope: ReadFilters | None = None,
) -> dict[str, tuple[str, ...]]:
    """For each bare decision key, up to `ELSEWHERE_MAX` namespaces other than `home_ns`
    that the caller reads (`may_read_ns`) and that hold a live decision at the key in the
    caller's read scope (`scope`, else the request's; one that does not resolve hints
    nothing), in name order; () for a key with none. The write answer asks it for its
    writer, a document read for its reader, so a hint never names a namespace the person
    shown it cannot read.

    The holders are the namespaces of the org holding an active record at the key that the
    caller's labels admit (`records.namespaces_holding`), the first `_HINT_HOLDERS_MAX` of
    them in name order: those the caller cannot reach or whose rows lie outside its read
    scope are among them. The walk checks and reads them `_HINT_HOLDERS_AT_ONCE` at a time
    and stops once it has named `ELSEWHERE_MAX`, so before its deadline a holder it does not
    name takes the place of none it names; past the bound it names no namespace. At its
    deadline (`_walk_deadline`) it cuts the checks and reads under way and names, of the
    holders it walked, those whose check and read finished, never one whose did not. Past
    the deadline, the time the walk spent on holders before a readable one, of its key and
    of the keys walked before it, keeps the hint from naming that one: that time depends on
    records the caller cannot read, as the request's wall time does. What the pass reads
    grows with records the caller cannot read, so inside a request it runs apart from it, as
    the lookup of an id's holders does (`id_namespace.apart_blocks`): none of its statements
    counts in the request's figures, it reads and fills copies of the request's memos, of
    those bound to its principal and of its collection limits, so no later read of the
    request skips a statement for what it learned or fails on a read that failed there, and
    nothing its scopes let in, count or leave out reaches the run's record or the answer's
    per-item entry. The lookups run without `scopes`, so what the org-wide scope's build
    notes for the caller stays the request's. The walk runs with them
    (`id_namespace.apart_read`): the reach check of a holder, its label scope and its read
    note nothing on the request, no check a repeat must pass, platform grant, audience cut,
    mirror mark, degraded read or check that could not be verified, as a hidden row answers
    like a missing one. Each namespace the walk named is then checked and read again without
    `scopes`, so the request takes what the check and the read of a namespace a hint names
    note, a check there that could not be verified marking it answered unverified once the
    pass ends (`fail_closed.noting_unverified_private`); a namespace that read finds no live
    row in is not named. The reach check the callers pass
    (`decision_mark_reads.reads_namespace`) counts a grant it could not read as no and marks
    nothing. A failed lookup, or a failed check or read of a namespace the walk named, fails
    the pass; a holder whose check or read fails in the walk is left out, as one with no
    live row in scope, so the answer does not change with a failure at a holder the caller
    may not read, and once the walk ends its failures are logged in one line where
    diagnostics are public (`_log_unread`).

    Once the pass ends, the run's record takes what each namespace a hint names rests on,
    as a read of those rows notes them (`_note_named`): each live row in scope that named
    it, with its label columns, a derived shadow's row with its label set. A namespace
    walked and not named notes nothing."""
    wanted = sorted({k for k in keys if is_decision_key(k)})
    reader = _caller_scope(scope)
    if reader is None or not wanted:
        return dict.fromkeys(wanted, ())

    async def named(key: str, ns: str) -> _Named | None:
        if not await may_read_ns(ns):
            return None
        rows = await records.decision_rows_in_scope(org, ns, [key], scope=reader, labelled=True)
        live = tuple(r for r in rows.get(key, ()) if r.live)
        return _Named(ns, live) if live else None

    async def holders(key: str) -> list[str]:
        # One more than the walk's bound: `home_ns` may be among them.
        held = await records.namespaces_holding(org, key, limit=_HINT_HOLDERS_MAX + 1)
        return [ns for ns in held if ns != home_ns][:_HINT_HOLDERS_MAX]

    unread: list[tuple[str, str]] = []

    async def walked(key: str, ns: str) -> _Named | None:
        try:
            return await named(key, ns)
        except Exception as e:  # noqa: BLE001 — a holder the walk cannot read is left out of the hint, never named
            unread.append((ns, error_summary(e)))
            return None

    async def batch(key: str, part: tuple[str, ...], left: float) -> list[_Named | None]:
        # The holders of `part` whose check and read finish within `left`, in name order;
        # the rest are cut, and no sibling outlives the batch (as `gather_or_cancel`).
        tasks = [asyncio.ensure_future(walked(key, ns)) for ns in part]
        try:
            await asyncio.wait(tasks, timeout=left)
            return [t.result() if t.done() and not t.cancelled() else None for t in tasks]
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def walk(key: str, held: list[str]) -> list[str]:
        found: list[str] = []
        for part in batched(held, _HINT_HOLDERS_AT_ONCE):
            if (left := deadline - time.monotonic()) <= 0:
                break
            checked = await batch(key, part, left)
            found += [h.namespace for h in checked if h is not None]
            if len(found) >= ELSEWHERE_MAX:
                break
        return found[:ELSEWHERE_MAX]

    async def again(key: str, first: list[str]) -> list[_Named]:
        checked = await gather_or_cancel(*(named(key, ns) for ns in first))
        return [h for h in checked if h is not None]

    def kept[T](work: Coroutine[Any, Any, T]) -> Coroutine[Any, Any, T]:
        return noting_unverified_private(work, *apart_blocks(scopes=False, shared=_HINTS))

    held = await kept(bounded_gather(_HINT_KEYS_AT_ONCE, (holders(k) for k in wanted)))
    deadline = _walk_deadline()
    named_first = await apart_read(
        bounded_gather(_HINT_KEYS_AT_ONCE, (walk(k, h) for k, h in zip(wanted, held, strict=True))),
        shared=_HINT_WALK,
    )
    _log_unread(org, unread)
    hints = await kept(
        bounded_gather(
            _HINT_KEYS_AT_ONCE, (again(k, w) for k, w in zip(wanted, named_first, strict=True))
        )
    )
    for named_at in hints:
        for holder in named_at:
            _note_named(holder)
    return {k: tuple(h.namespace for h in at) for k, at in zip(wanted, hints, strict=True)}


def _walk_deadline() -> float:
    """When a hint pass's walk starting now stops (monotonic): `_HINT_WALK_S` on, and
    under a source's claim (`rmt_carry.lease_end`) no later than `_HINT_CLAIM_RESERVE_S`
    before the claim's block ends, so the write it runs in still has that long for the
    rest of its work there: a cut block fails a write that is already stored."""
    budget = time.monotonic() + _HINT_WALK_S
    end = rmt_carry.lease_end()
    return budget if end is None else min(budget, end - _HINT_CLAIM_RESERVE_S)


def _log_unread(org: str, unread: list[tuple[str, str]]) -> None:
    """Log in one line how many holders a hint pass's walk left out for a failed check or
    read, naming up to `_UNREAD_NAMED` of them that no line named today (`LogOnce`, per
    `org`, holder and error); only the named are kept, so a later pass names the next.
    `LogOnce` names none where diagnostics are not public (under private work, or in a
    request a mirror marked, where `public_log` drops every other line of the request), so
    no line is written and no key kept there. The line is written in an empty context, so
    no request id or trace context rides it."""
    day = utc_now().date()
    failed = sorted(set(unread))
    named: list[tuple[str, str]] = []
    for u in failed:
        if len(named) == _UNREAD_NAMED:
            break
        if _UNREAD_LOGGED.first((org, *u), day):
            named.append(u)
    if not named:
        return
    contextvars.Context().run(
        log.warning,
        "namespace hints of org %s left out the holders whose check or read failed (%d), "
        "among them %s",
        log_value(org),
        len({ns for ns, _ in unread}),
        ", ".join(f"{log_value(ns)} ({error})" for ns, error in named),
    )


class _Named(NamedTuple):
    """A namespace a hint names, with its live rows at the key in the caller's read scope
    (`records.decision_rows_in_scope`, `labelled`): what made the hint name it. The
    records the lookup found it by are not among them: that lookup applies neither the
    read scope nor liveness."""

    namespace: str
    rows: tuple[ScopedRow, ...]


def _note_named(holder: _Named) -> None:
    """Note on the run's record what a hint naming `holder` rests on, as a read of those
    rows notes them, beside the rows the reply notes (`request_work.note_served_aside`):
    each live row with its label columns, its target the named namespace, a derived
    shadow's row with its label set."""
    for r in holder.rows:
        request_work.note_served_aside(
            r.namespace, label_set_id=r.label_set_id, reach_removed=r.reach_removed
        )


async def changed_since(
    org: str, namespace: str, cursor: ChangeCursor, *, limit: int, until: int = NO_UNTIL
) -> DecisionChanges:
    """The decision keys of `namespace` whose rows or records took a version after
    `cursor` and below `until`, oldest first, at most `limit`, and where the next read
    starts when cut (`upstream_reads.decision_changes_since`). System scope: a caller
    serves no text from it."""
    return await upstream_reads.decision_changes_since(
        org, namespace, cursor, limit=limit, until=until
    )


async def lapsed_since(
    org: str, namespace: str, cursor: LapseCursor, *, until: datetime, limit: int
) -> DecisionLapses:
    """The decision keys of `namespace` whose live rows lapsed after `cursor` and before
    `until`, and the next lapse ahead (`upstream_reads.decision_lapses_since`): a lapse
    writes no version, so no delta read sees it."""
    return await upstream_reads.decision_lapses_since(
        org, namespace, cursor, until=until, limit=limit
    )


def _caller_scope(scope: ReadFilters | None) -> ReadFilters | None:
    """`scope`, else the current request's read scope; None when that does not resolve."""
    if scope is not None:
        return scope
    try:
        return request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return None


def _by_namespace(refs: Iterable[Ref]) -> dict[str, list[str]]:
    """The decision keys of `refs` by namespace; a reference to any other key reads as
    nothing."""
    out: dict[str, list[str]] = {}
    for ns, key in refs:
        if is_decision_key(key):
            out.setdefault(ns, []).append(key)
    return out
