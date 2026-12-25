"""The record of which namespaces each run read (docs/features/runs.md).

Before a content reply leaves, `record_reply` writes each namespace the reply serves an
item from, with the namespace's incarnation, under the request's run when that run is in
the caller's family (`server.memory.domain.labels`), and, for a bot, under its token's run
key too. The record is one waited insert every replica can read
(`server.memory.store.run_reads`). A bot that can write is served only a read whose record
was stored: otherwise its reply is refused, 503 `run_label_unavailable`, and nothing it
read reaches it. A person's read is served whatever the store says: its run is marked
incomplete instead, with a plain insert that lands while the quorum is lost. A read-only
bot without a companion writer records nothing, because nothing it reads can be written. A
stored answer an idempotency key replays is recorded alike, under the resend's run and
token, before it is served (`record_replay`).

Whether and where a call records is decided before its handler runs (`recording`), so a
refusal that does not depend on the answer comes before the call changes anything. A call
that writes (`content_writes.WRITES`) is never refused after its handler: its write has
landed, and a client told to resend it would write again. Its record not stored marks its
run keys incomplete, whoever made it, and its reply is served. Any other content call is
a read, an audited one or one above the viewer role included.

Nothing is written unless every live replica runs the table's migration (`gate`): an
older replica's erasure has no step for it, so a row written while one serves could outlive
an erasure it runs, and until then a fleet that cannot be read counts as one where it may
serve. Once a process found that it held, which the deployment keeps (`store.GATE_KEY`) so a
process started later knows it too, a fleet that loses it (an older build serves again)
refuses the calls of bots that can write with the fleet gate's one refusal, and one that
cannot be read refuses them as a record that could not be stored. A person's read is then
served unrecorded and its run unmarked, as an older build serves its own.

`reads_of` reads a run's record back, following `parent` rows to the runs it continues,
and `label_reads` only the reads a write's label takes of it; `cited` reads those of a run
a write cites, once the writer may cite it.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, NoReturn, Protocol

from pydantic import BaseModel

from server.auth import bot_flags, machines, namespace_labels, own_namespace, reach
from server.core import grant_cache, instances, label_scope, naming, pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now, naive_utc_now_ms, to_naive_utc
from server.core.diagnostics import public_diagnostics
from server.core.errors import (
    RUN_LABEL_UNAVAILABLE_TEXT,
    DerivationUnknownError,
    RunLabelUnavailableError,
    ScopeTooLargeError,
)
from server.core.request_work import Served
from server.core.ttl_cache import MISS, TtlCache
from server.memory.domain import labels
from server.memory.domain.labels import Claims, Principal
from server.memory.domain.run_reads import (
    BEGIN,
    ERASED_KIND,
    INCOMPLETE,
    PARENT,
    PARENT_CHAIN_MAX,
    READ,
    READS_MAX,
    BeginRow,
    RunReads,
    ServedEntry,
    entry_text,
    subjects_of,
)
from server.memory.store import run_reads as store
from server.memory.store import run_reads_pg
from server.observability import metrics, run_context
from server.operations.base import Role
from server.operations.content import returns_content
from server.operations.content_writes import WRITES
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.auth.namespace_labels import NamespaceLabelFacts
    from server.operations.base import Operation

log = logging.getLogger(__name__)

# A failed statement of the record; the run-begin path refuses on it.
RunReadsUnavailable = store.RunReadsUnavailable

Gate = Literal["open", "closed", "lost", "unknown"]
# What an erasure tells one reader's rows apart by: the namespace that holds its session,
# the session, and the subjects a user erasure matches (`subjects_of`).
type Reader = tuple[str, str, tuple[str, ...]]

# The read rows a process stored, by run key, namespace, incarnation, audience and reader
# (`Reader`), so a second reply over the same namespaces writes nothing. Put only once an
# insert is acknowledged. Another reader's read of the same namespace is a row of its own:
# an erasure that deletes one reader's rows leaves the other's read recorded. An erasure
# that deletes rows makes the entries that stand in for them stale: a namespace erasure
# gives the namespace a new incarnation, and a user or session erasure moves the org's
# watermark (`ERASED_KIND`), whose mark each key holds too.
_SeenKey = tuple[str, str, str, int, str, Reader, int]
_seen: TtlCache[_SeenKey, bool] = TtlCache(300, name="memory.run_reads_seen", maxsize=200_000)
# Each run's earliest begin row, once read: a run's family never changes. A run with none
# is kept as None for `_NO_BEGIN_TTL_S`, so a run used without one costs a read that often
# rather than one a reply; a begin row this process writes drops the entry.
_families: TtlCache[tuple[str, str], BeginRow | None] = TtlCache(
    300, name="memory.run_reads_families", maxsize=50_000
)
# not a setting: how long this process misses a begin row another replica wrote
_NO_BEGIN_TTL_S: Final = 5.0
# When each key's line was last logged, in monotonic seconds, so it repeats once a minute at
# most: a refusal's cause, or `unmarked:<cause>` for a call that wrote served unmarked.
_logged: dict[str, float] = {}
_LOG_EVERY_S: Final = 60.0  # not a setting: how often a log line repeats, not what Loom does
# How the table is stored, for Health: read at most once an hour, and a read that failed is
# kept as None as long.
# not a setting: a health hint; an hour-old shape only shows or clears the warning up to an
# hour late, and `loom doctor` reads it fresh
_SHAPE_TTL_S: Final = 3600.0
_shape: tuple[float, str | None] | None = None


@dataclass(frozen=True, slots=True)
class Ident:
    """The identity columns of a row: the agent, end user and session the request read
    as, the namespace it named as its own (which holds the session), and its token's
    subject."""

    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    namespace: str = ""
    actor: str = ""


def _reader(p: Principal, ident: Ident) -> Reader:
    return (ident.namespace, ident.session_id, tuple(_subjects(p, ident)))


def _subjects(p: Principal, ident: Ident, namespace: str = "") -> list[str]:
    return subjects_of(
        user_id=ident.user_id,
        actor=ident.actor,
        family=p.family,
        principal_set=p.principal_set,
        namespace=namespace,
    )


def request_run() -> str:
    """The run a request's reads and writes belong to: the run its `X-Loom-Run-Id`
    header names, else the MCP session's run; '' for none."""
    return run_context.claimed_run() or run_context.current_session_run()


def claims_of(auth: AuthInfo) -> Claims:
    """What the writer rule reads of a request's token."""
    return Claims(
        subject=str(auth.subject or ""),
        token_id=str(auth.token_id or ""),
        act=str(auth.act or ""),
        impersonated_by=str(auth.impersonated_by or ""),
        is_service_account=bool(auth.is_service_account),
        creator=str(auth.creator or ""),
        reads_as_creator=bool(auth.reads_as_creator),
        bot_flagged=bool(auth.bot_flags.in_token()),
        person=own_namespace.person_behind(auth),
        credential_kind=str(auth.credential_kind or ""),
    )


def principal(auth: AuthInfo | None) -> Principal | None:
    """The writer of a request; None with auth off."""
    return labels.principal_of(None if auth is None else claims_of(auth))


def credential_kind(auth: AuthInfo) -> str:
    """The kind of credential a request writes as (`labels.writer_of`): the kind its token
    names, else the kind its other claims show, and a bot's kind for a caller acting for a
    person, whatever its token names."""
    return labels.writer_of(claims_of(auth))[1]


def bot_family(auth: AuthInfo) -> str:
    """The run family of a request that follows the bot rules, '' for a person's: the bot
    a person entry of its label names (`namespace_labels.install`)."""
    p = principal(auth)
    return p.family if p is not None and p.rule == "bot" else ""


def working_bot(p: Principal | None) -> str:
    """The registered bot whose working namespaces a request reads in place of themselves
    (`served_entries`): its bot's name when it follows the bot rules, else ''."""
    return p.bot_name if p is not None and p.rule == "bot" else ""


@dataclass(slots=True)
class GateState:
    """What this process knows of the gate (`gate`): whether it opened in the deployment,
    and the statements on the deployment's key (`store.GATE_KEY`)."""

    # This process found every live replica at the migration, or read the key: then the
    # key is never read again.
    opened: bool = False
    # The key is stored, created here or read: then it is never written again.
    key_held: bool = False
    # Until when (monotonic) the key's last answer stands, and that answer: one read absent,
    # or one that could not be read (taken as opened), is read again a heartbeat later.
    key_until: float = -math.inf
    key_answer: bool = False
    # Until when (monotonic) a key that could not be created is not tried again.
    create_after: float = -math.inf
    # The lock of the key's statements, with the event loop it binds to (`turn`).
    lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None

    def turn(self) -> asyncio.Lock:
        """One statement on the key at a time (a lock per event loop: one binds to its
        loop), so the replies that reach the key together wait for one create or one
        read."""
        loop = asyncio.get_running_loop()
        if self.lock is None or self.lock[0] is not loop:
            self.lock = (loop, asyncio.Lock())
        return self.lock[1]


_gate_state = GateState()


def _reset_for_tests() -> None:
    """Forget what this process knows of the gate, as a process that just started."""
    global _gate_state
    _gate_state = GateState()


async def gate() -> Gate:
    """`open` once every live replica runs the table's migration. Until a process of the
    deployment found that (`_opened`), `closed`, a fleet that cannot be read included: an
    older build may still serve. After it, `lost` when a read finds an older build serving
    again, and `unknown` when the fleet cannot be read, in a process started since too."""
    at = await instances.live_replicas_at(get_client(), store.MIGRATION)
    if at:
        _gate_state.opened = True
        if not _gate_state.key_held:
            await _note_opened()
        return "open"
    if not await _opened():
        return "closed"
    return "unknown" if at is None else "lost"


async def _note_opened() -> None:
    """Keep that the gate opened in the deployment's key, so a process started later never
    takes a fleet it cannot read for one that never opened. A key not created is tried
    again a heartbeat later; the record goes ahead meanwhile."""
    state = _gate_state
    async with state.turn():
        if state.key_held or time.monotonic() < state.create_after:
            return
        try:
            await store.note_gate_opened()
        except RunReadsUnavailable as e:
            state.create_after = time.monotonic() + float(settings.instance_heartbeat_seconds)
            log.warning("run record gate key not written: %s", e)
            return
        state.key_held = True


async def _opened() -> bool:
    """Whether the gate opened in this deployment: as this process found it, else as the
    deployment's key reads, read at most once a heartbeat while it is absent. A key that
    cannot be read counts as opened, so a bot that can write is refused rather than served
    a read that goes unrecorded."""
    state = _gate_state
    if state.opened:
        return True
    async with state.turn():
        if state.opened:  # found by a reply that held the turn first
            return True
        now = time.monotonic()
        if now < state.key_until:
            return state.key_answer
        try:
            opened = await store.gate_opened()
        except RunReadsUnavailable as e:
            log.debug("run record gate key not read: %s", e)
            opened = None
        if opened:
            state.opened = state.key_held = True
            return True
        state.key_until = now + float(settings.instance_heartbeat_seconds)
        state.key_answer = opened is None
        return state.key_answer


@dataclass(frozen=True, slots=True)
class Recording:
    """What a content call records, decided before its handler runs (`recording`): its
    org and writer, the identity of its rows, the audience its reads are served for, the
    run keys they go under, and the caller's own session run that has no begin row yet
    ('' for none), whose begin row goes with the first read recorded under it."""

    org: str
    principal: Principal
    ident: Ident
    audience: str
    keys: tuple[str, ...]
    begins: str = ""


async def recorded_writer(
    org: str, auth: AuthInfo | None, *, refuses: bool = True
) -> Principal | None:
    """The writer of a call whose record goes ahead; None when nothing is recorded: auth
    off, the gate closed (an older build may serve), a read-only bot without a companion,
    and a person while an older build serves again or the fleet cannot be read once the
    gate opened. A bot that can write is refused then: the fleet gate's refusal while an
    older build serves again, and `run_label_unavailable` with cause `fleet_unread` while
    the fleet cannot be read; with `refuses` false, nothing is recorded for it either."""
    if auth is None or not settings.auth_actually_required():
        return None
    state = await gate()
    if state == "closed":
        return None
    p = principal(auth)
    if p is None or not await recorder(org, p, auth):
        return None
    if state == "open":
        return p
    if p.rule == "bot" and refuses:
        if state == "lost":
            raise machines.rollout_refusal()
        refuse(p, "fleet_unread")
    return None


async def recording(
    op: Operation, auth: AuthInfo | None, org: str, input_obj: Any, namespace: str | None
) -> Recording | None:
    """What a content call's reply records, decided before its handler runs, so a refusal
    that does not depend on the answer comes before the call changes anything: the fleet's
    (`recorded_writer`); that of a call whose request names a run that cannot be read, a
    person's included (cause `store_unavailable`): whose run it is is then unknown, so the
    run can be neither recorded nor marked; and, under the Postgres authority, the 422 of
    a request whose rows Postgres could not index (`run_reads_pg.refuse_unstorable`). None
    when nothing is recorded, a call under no run of the caller's family and no token run
    included. `namespace` is the one the gate addressed."""
    if not returns_content(op):
        return None
    p = await recorded_writer(org, auth)
    if p is None:
        return None
    bound = reach.current()
    audience = bound.audience.wire() if bound is not None else ""
    try:
        keys, begins = await _keys(org, p, audience)
    except RunReadsUnavailable as e:
        refuse(p, "store_unavailable", e)
    if not keys:
        return None
    ident = identity(input_obj, p, namespace)
    if pg.enabled():
        # Any row of the reply's: the longest kind, with room for any namespace it serves.
        for key in keys:
            run_reads_pg.refuse_unstorable(
                _row(org, key, INCOMPLETE, "", 0, audience, p, ident),
                room=run_reads_pg.NAMESPACE_ROOM,
            )
    return Recording(org, p, ident, audience, tuple(keys), begins)


async def record_reply(
    rec: Recording, op: Operation, namespace: str | None, served: Served, answer: Any = None
) -> None:
    """Record the namespaces a content reply serves from (`served_names`) before it
    leaves, as `recording` decided. A read whose record was not stored raises
    `RunLabelUnavailableError` for a bot that can write; a person's is served once each
    run key is marked incomplete, and refused when no marker lands either. A call that
    writes (`content_writes.WRITES`) has written by now: its record not stored marks the
    run keys, whoever made it, and its reply is served. An answer too large to read its
    namespaces from refuses a bot that can write as a request to narrow (`refuse`)."""
    if served.unknown:
        await _failed(rec, op, "served_unknown")
        return
    await _record_served(rec, op, namespace, served, answer)


async def record_replay(
    rec: Recording,
    op: Operation,
    namespace: str | None,
    answer: Any,
    checked: Iterable[str],
    served: Iterable[str],
) -> None:
    """Record what a stored answer serves before it is replayed, as `record_reply` records
    a handler's: the resend's run and token need not be the first call's. No handler runs,
    so the record takes what the first call's handler noted it served from, which its
    stored answer keeps (`served`), as `served_names` takes a handler's notes, beside
    each namespace the first call's handler was admitted on (`checked`): a superset of
    what the first call recorded. The stored answer keeps no label columns of its rows,
    so each of those namespaces records what any row of it could carry (`_replayed`)."""
    await _record_served(rec, op, namespace, Served(set(served)), answer, checked, replay=True)


async def _record_served(
    rec: Recording,
    op: Operation,
    namespace: str | None,
    served: Served,
    answer: Any,
    checked: Iterable[str] = (),
    *,
    replay: bool = False,
) -> None:
    try:
        names = served_names(op, namespace, served, answer) | set(checked)
    except AnswerTooLarge:
        await _failed(rec, op, ANSWER_TOO_LARGE)
        return
    if replay:
        await _replayed(rec.org, served, names)
    elif not served.namespaces and not _served_none(op, answer):
        # A handler that noted no row may still have served one of each shadow its label
        # scopes let in: every set the request reads there.
        served.fallback_shadows.update(served.admitted)
    await _record(rec, op, names, served)


# The answer fields that hold every row a reply of these content ops serves: a keyed
# read's `found`, the items of a search, a history or a timeline. An answer whose fields
# are all empty served no row (`_served_none`).
_SERVED_IN: Final[Mapping[str, tuple[str, ...]]] = {
    "memory.get": ("found",),
    "memory.search": ("results", "taken_up_results", "private_results"),
    "memory.history": ("rows",),
    "memory.timeline": ("events",),
    "knowledge.get": ("found",),
    "knowledge.search": ("results", "rows", "facet_counts", "glossary"),
}


def _served_none(op: Operation, answer: Any) -> bool:
    """Whether `answer` says its reply served no row: each field of it that holds the rows
    a reply of `op` serves is empty (`_SERVED_IN`). False for any other op, and for an
    answer without those fields."""
    fields = _SERVED_IN.get(op.name)
    return fields is not None and not any(getattr(answer, f, True) for f in fields)


async def _replayed(org: str, served: Served, names: Iterable[str]) -> None:
    """Note on `served` what any row of `names` could carry, for a replayed answer whose
    rows' label columns are not kept: each one's target removals, and each set the request
    reads in its shadow (`label_scope.scope`)."""
    targets = sorted({naming.target_of(n) for n in names if n and n != "-"})
    if not targets:
        return
    scope = await label_scope.scope(org, targets)
    served.fallback_targets.update(targets)
    served.fallback_shadows.update(scope.shadows)
    served.fallback_shadows.update(scope.capped)
    for shadow, ids in scope.shadows.items():
        served.admitted.setdefault(shadow, set()).update(ids)
    for shadow, entries in label_scope.sql_admitted(scope).items():
        served.capped.setdefault(shadow, set()).update(entries)


async def _record(rec: Recording, op: Operation, names: set[str], served: Served) -> None:
    """Store `names`, and what the label columns of the rows of `served` add
    (`label_entries`), as the reads of `rec`'s run keys; a record not stored goes to
    `_failed`."""
    p, ident = rec.principal, rec.ident
    names = {naming.target_of(n) for n in (*names, *served.fallback_shadows) if n and n != "-"}
    if not names:
        return
    try:
        # Read on every reply, before `_seen`: a namespace erasure gives the namespace a
        # new incarnation and deletes its rows, so a read after it is a row to write again.
        entries = await _entries(rec.org, names, bot=working_bot(p))
        if label_held := await label_entries(rec.org, served):
            entries = sorted({*entries, *label_held}, key=lambda e: (e.namespace, e.incarnation))
    except namespace_labels.LabelStateUnavailable as e:
        await _failed(rec, op, "label_state", e)
        return
    reader = _reader(p, ident)
    # A user or session erasure deletes rows without a new incarnation: it moves this.
    erased = grant_cache.mark(rec.org, ERASED_KIND)
    seen: dict[tuple[str, ServedEntry], _SeenKey] = {
        (key, entry): (
            rec.org,
            key,
            entry.namespace,
            entry.incarnation,
            rec.audience,
            reader,
            erased,
        )
        for key in rec.keys
        for entry in entries
    }
    fresh = [pair for pair, seen_key in seen.items() if seen_key not in _seen]
    rows = [_row(rec.org, rec.begins, BEGIN, "", 0, "", p, ident)] if rec.begins else []
    rows += [
        _row(rec.org, key, READ, entry.namespace, entry.incarnation, rec.audience, p, ident)
        for key, entry in fresh
    ]
    if not rows:
        return
    try:
        await _reads().insert(rows)
    except RunReadsUnavailable as e:
        await _failed(rec, op, "store_unavailable", e)
        return
    for pair in fresh:
        _seen.put(seen[pair], True)
    if rec.begins:
        _families.pop((rec.org, rec.begins))
    metrics.count_run_reads_recorded(len(rows))


async def recorder(org: str, p: Principal, auth: AuthInfo) -> bool:
    """Whether the request's reads are recorded: a person's always; a bot's when it can
    write, or when a companion writer writes what it reads. A read-only bot without a
    companion records nothing."""
    if p.rule == "person":
        return True
    flags = auth.bot_flags
    if flags.companion_writer:
        return True
    if flags.read_only:
        return False
    if p.act or p.impersonated_by:
        # A delegated read carries the person's roles: the bot's row says what it is.
        if not p.bot_name:
            return True
        try:
            row = await bot_flags.for_subject(org, p.bot_name)
        except Exception as e:  # noqa: BLE001 — an unread bot row records; the record then fails closed on its own write
            log.warning("bot flags of a delegated read not read: %s", type(e).__name__)
            return True
        return not (row.read_only and not row.companion_writer)
    return _may_write(auth)


def _may_write(auth: AuthInfo) -> bool:
    """Whether a bot's own token can write anywhere."""
    return (
        auth.has_role(Role.WRITER)
        or bool(auth.write_namespaces)
        or ((best := auth.best_ns_role()) is not None and best >= Role.WRITER)
    )


# The input fields through which a request reads namespaces besides the one the gate
# checked: a list of them, a scope that takes in several, or a repository group's members.
MANY_NAMESPACES: Final = frozenset({"namespaces", "namespace_scope", "repo_group"})


def addresses_one(op: Operation) -> bool:
    """Whether the gate addresses the op to the one namespace its reply speaks of: the
    op's input names it (`namespace`), the gate checks the caller on it, not on a row's,
    and the input names no other. An op whose input names no namespace, such as
    `erasure.export`, is addressed to none, whatever its handler reads."""
    fields = op.input_model.model_fields.keys()
    return (
        "namespace" in fields
        and not op.row_scoped
        and not op.skip_namespace_authz
        and not MANY_NAMESPACES & fields
    )


def served_names(op: Operation, namespace: str | None, served: Served, answer: Any) -> set[str]:
    """The namespaces a reply serves from. For an op addressed to one namespace, when the
    gate checked one (`namespace`), that one and every one its handler noted. For any
    other, those its handler noted, else the namespace of each item of its answer
    (`answer_namespaces`) and the one the gate checked, the request's or the plane's
    default: the reply has told the caller, at the least, what that one holds or lacks.
    Each item of the answer it takes is noted on `served` as a row whose label columns the
    record has not seen (`fallback_shadows`, `fallback_targets`). Raises `AnswerTooLarge`."""
    gated = _gated(op, namespace)
    if gated and addresses_one(op):
        return served.namespaces | gated
    if served.namespaces:
        return set(served.namespaces)
    items = answer_namespaces(answer)
    for n in items:
        (served.fallback_shadows if naming.is_shadow(n) else served.fallback_targets).add(n)
    return items | gated


def _gated(op: Operation, namespace: str | None) -> set[str]:
    """The namespace the gate checked, when the reply speaks of it: not for an op addressed
    by a row's id, whose gate checks no row's namespace."""
    return set() if namespace in (None, "", "-") or op.row_scoped else {str(namespace)}


# The most containers (models, mappings, lists and tuples) `answer_namespaces` visits in one
# answer; an answer that holds more is not recorded (`ANSWER_TOO_LARGE`).
# not a setting: bounds how many containers the walk visits on the event loop; reply budgets
# keep an answer far below it
ANSWER_NODES_MAX: Final = 200_000
# The cause of a reply whose answer holds more containers than that: the same request always
# answers alike, so a bot that can write is told to narrow it rather than to retry.
ANSWER_TOO_LARGE: Final = "answer_too_large"
ANSWER_TOO_LARGE_TEXT: Final = (
    "This answer holds more items than Loom reads to record which namespaces this run "
    "read, so it was not sent. Ask for fewer items: a lower limit or a narrower scope."
)


class AnswerTooLarge(Exception):
    """An answer holds more containers than `answer_namespaces` visits."""


def answer_namespaces(answer: Any) -> set[str]:
    """The `namespace` of each item an answer holds, at any depth: the namespaces a reply
    of a multi-namespace op whose handler noted none serves from."""
    found: set[str] = set()
    stack: list[Any] = [answer]
    seen = 0
    while stack:
        node = stack.pop()
        seen += 1
        if seen > ANSWER_NODES_MAX:
            raise AnswerTooLarge
        if isinstance(node, BaseModel):
            node = node.__dict__
        if isinstance(node, Mapping):
            value = node.get("namespace")
            if isinstance(value, str) and value:
                found.add(value)
            stack.extend(
                v for v in node.values() if isinstance(v, (BaseModel, Mapping, list, tuple))
            )
        elif isinstance(node, (list, tuple)):
            stack.extend(v for v in node if isinstance(v, (BaseModel, Mapping, list, tuple)))
    return found


async def _keys(org: str, p: Principal, audience: str) -> tuple[list[str], str]:
    """The run keys a request's reads go under, and the caller's own session run when it
    has no begin row yet ('' for none). The request's run counts only when its earliest
    begin row names the caller's family: a header alone never adds reads to another
    family's run."""
    keys: list[str] = []
    begins = ""
    rid = request_run()
    if rid:
        b = await family_of_run(org, rid)
        if b is not None:
            if b.family == p.family:
                keys.append(labels.run_key(rid))
        elif rid == run_context.current_session_run():
            # The transport derived the session's run from the caller's own subject.
            begins = labels.run_key(rid)
            keys.append(begins)
    if p.rule == "bot" and p.token_id:
        keys.append(labels.token_run_key(p, audience))
    return keys, begins


async def _entries(org: str, names: Iterable[str], *, bot: str = "") -> list[ServedEntry]:
    """Each namespace served with its incarnation, and each namespace its default label
    names with that one's, a working namespace of `bot` as `served_entries` reads it."""
    served = list(names)
    return served_entries(await label_state(org, served), served, bot=bot)


async def label_state(
    org: str, served: Iterable[str], *, also: Iterable[str] = ()
) -> dict[str, NamespaceLabelFacts]:
    """The label state of each of `served` and of each namespace its default label names,
    with that of `also` in the same read: one read of their incarnations, and one more
    only when a default label names a namespace outside them; nothing for no name. Raises
    `LabelStateUnavailable`."""
    names, others = list(served), list(also)
    if not names and not others:
        return {}
    known = dict(await namespace_labels.facts(org, [*names, *others]))
    labelled = {k for n in names for k in known[n].default_label} - known.keys()
    if labelled:
        known.update(await namespace_labels.facts(org, labelled))
    return known


def served_entries(
    known: Mapping[str, NamespaceLabelFacts], names: Iterable[str], *, bot: str = ""
) -> list[ServedEntry]:
    """What a read of each of `names` records, from their `label_state`: its own entry
    and those of the namespaces its default label names. A working namespace of `bot` (its
    `working_for` names the bot, and it has a default label) passes on its default label
    in place of itself: its rows' own labels are recorded beside it (`label_entries`)."""
    found = {
        ServedEntry(n, int(known[n].incarnation))
        for name in names
        for n in (*_own_entry(name, known[name], bot), *known[name].default_label)
    }
    return sorted(found, key=lambda e: (e.namespace, e.incarnation))


def _own_entry(name: str, f: NamespaceLabelFacts, bot: str) -> tuple[str, ...]:
    """`name` as a read of it records itself: none for a working namespace of `bot`."""
    return () if bot and bot in f.working_for and f.default_label else (name,)


async def label_entries(org: str, served: Served) -> set[ServedEntry]:
    """What the label columns of the served rows add to the record: each entry of each
    shadow row's label set, read again for a set this process has not seen, a person
    entry at incarnation 0; the namespace part of each removal a row carries. A shadow
    noted without set ids records every set the request may read there, and a target or
    shadow noted without removals every removal of its target's summary, each counted
    (`loom.run.reads_label_fallback`). On a shadow whose sets its statements judged in SQL
    (`Served.capped`), a set the loader did not read records every entry the request held
    there, which that set is made of. LabelStateUnavailable when a set or the summary
    cannot be read, or a shadow row's set is not found: the record fails closed."""
    out = {_served_entry(e) for e in served.removals}
    wanted: dict[str, set[int]] = {}
    for shadow, set_id in served.label_sets:
        wanted.setdefault(shadow, set()).add(set_id)
    for shadow in served.fallback_shadows:
        wanted.setdefault(shadow, set()).update(served.admitted.get(shadow, ()))
        # The statement may have served a set the loader did not read.
        out |= {_served_entry(e) for e in served.capped.get(shadow, ())}
        metrics.count_run_reads_label_fallback("shadow")
    if wanted:
        out |= {_served_entry(e) for e in await _set_entries(org, wanted, served.capped)}
    for _ in served.fallback_targets:
        metrics.count_run_reads_label_fallback("target")
    # A shadow row's removals are its target's too.
    summary = served.fallback_targets | {naming.target_of(s) for s in served.fallback_shadows}
    if summary:
        held = await namespace_labels.removal_holders(org, summary)
        out |= {ServedEntry(ns, inc) for ns, inc in held}
    return out


async def _set_entries(
    org: str, wanted: Mapping[str, set[int]], capped: Mapping[str, set[str]]
) -> set[str]:
    """The entries of each `(shadow, label set ids)` of `wanted`: from what this process
    holds, then once more from the store for a shadow that lacks one of its ids. A set of
    a `capped` shadow that one read did not load is made of that shadow's held entries."""
    out: set[str] = set()
    for attempt in (0, 1):
        try:
            sets = await namespace_labels.shadow_sets(org, wanted)
        except Exception as e:  # an unread set fails the record, never records fewer entries
            raise namespace_labels.LabelStateUnavailable() from e
        missing: dict[str, set[int]] = {}
        for shadow, ids in wanted.items():
            held = dict(sets[shadow].sets) if shadow in sets else {}
            for set_id in ids:
                if set_id in held:
                    out.update(held[set_id])
                elif shadow in capped:
                    out.update(capped[shadow])
                else:
                    missing.setdefault(shadow, set()).add(set_id)
        if not missing:
            return out
        if attempt:
            break
        for shadow in missing:
            namespace_labels.drop_shadow_sets(org, shadow)
        wanted = missing
    raise namespace_labels.LabelStateUnavailable()


def _served_entry(entry: str) -> ServedEntry:
    """A label or removal entry (`<ns>#<inc>`) as a recorded read; a person entry whole, at
    incarnation 0."""
    return ServedEntry(*label_scope.entry_parts(entry))


def identity(input_obj: Any, p: Principal, namespace: str | None = None) -> Ident:
    """The identity columns from the request, as its read receipts name them, with the
    namespace it named as its own (else `namespace`, the one the gate addressed); the
    token's subject alone when the request names no reader."""
    from server.memory.app import read_receipts

    own = str(getattr(input_obj, "namespace", "") or namespace or "")
    try:
        reader = read_receipts.receipt_reader(input_obj)
    except Exception as e:  # noqa: BLE001 — the subjects and the family still reach the row
        log.debug("run record identity read from the token alone: %s", type(e).__name__)
        return Ident(namespace=own, actor=p.subject)
    return Ident(
        agent=reader.agent or "-",
        user_id=reader.user_id or "-",
        session_id=reader.session_id or "-",
        namespace=own,
        actor=reader.actor or p.subject,
    )


def _times() -> tuple[Any, Any]:
    """A row's `first_read_at` and its whole-second `expires_at`."""
    days = timedelta(days=int(settings.run_reads_retention_days))
    return naive_utc_now_ms(), naive_utc_now().replace(microsecond=0) + days


def _row(
    org: str,
    key: str,
    kind: str,
    namespace: str,
    incarnation: int,
    audience: str,
    p: Principal,
    ident: Ident,
) -> dict[str, Any]:
    now, expires = _times()
    return {
        "org": org,
        "run_key": key,
        "kind": kind,
        "namespace": namespace,
        "incarnation": int(incarnation),
        "audience": audience,
        "principal_set": p.principal_set,
        "family": p.family,
        "agent": ident.agent,
        "user_id": ident.user_id,
        "session_id": ident.session_id,
        "session_namespace": ident.namespace,
        "actor": ident.actor,
        "subjects": _subjects(p, ident, namespace),
        "first_read_at": now,
        "expires_at": expires,
    }


async def _failed(
    rec: Recording,
    op: Operation,
    cause: metrics.RunReadsIncompleteReason,
    error: BaseException | None = None,
) -> None:
    """A reply whose record was not stored: a bot's read is refused; any other reply is
    served once each run key is marked incomplete. A read whose marker does not land
    either is refused, a person's too; a call that wrote is served unmarked. Each served
    reply is counted by cause and by whether its runs were marked."""
    p = rec.principal
    wrote = op.name in WRITES
    if not wrote and p.rule == "bot":
        refuse(p, cause, error)
    try:
        await _mark_incomplete(rec)
    except RunReadsUnavailable as e:
        if not wrote:  # no write at all lands: the read is refused like a bot's
            refuse(p, "store", e)
        metrics.count_run_reads_incomplete(reason=cause, marked=False)
        _log_once(
            f"unmarked:{cause}",
            "run record not stored (%s), nor its marker, after a %s's call that wrote, "
            "which is served: %s",
            cause,
            p.rule,
            type(e).__name__,
        )
        return
    metrics.count_run_reads_incomplete(reason=cause, marked=True)


async def _mark_incomplete(rec: Recording) -> None:
    """One incomplete marker per run key, a plain insert that needs no quorum."""
    p, ident = rec.principal, rec.ident
    rows = [_row(rec.org, key, INCOMPLETE, "", 0, "", p, ident) for key in rec.keys]
    await (run_reads_pg.insert if pg.enabled() else store.insert_marker)(rows)


def _log_once(key: str, message: str, *args: object) -> None:
    """Log a warning at most once a minute per `key`. Where diagnostics are not public
    (a request a mirror marked) the line is dropped (`public_log`), so the key is not kept
    either: it would silence the next public call's line."""
    if not public_diagnostics():
        return
    now = time.monotonic()
    if now - _logged.get(key, -_LOG_EVERY_S) >= _LOG_EVERY_S:
        _logged[key] = now
        log.warning(message, *args)


def refuse(p: Principal, cause: str, error: BaseException | None = None) -> NoReturn:
    """Refuse a call whose run record was not, or cannot be, stored: a read once its
    handler answered, any content call before its handler runs, and a `run.begin` before
    its run opens: 503 `run_label_unavailable` with `cause`, counted by cause and logged
    once a minute each. A read whose answer is too large to read its namespaces from
    (`ANSWER_TOO_LARGE`) would be refused again on every resend: 422 `SCOPE_TOO_LARGE`
    with reason `answer_too_large` asks for a narrower one instead. A refused call serves
    nothing and changes nothing."""
    metrics.count_run_label_refusal(reason=cause)
    _log_once(
        cause,
        "run record not stored (%s), a %s's call refused: %s",
        cause,
        p.rule,
        type(error).__name__ if error is not None else "-",
    )
    if cause == ANSWER_TOO_LARGE:
        raise ScopeTooLargeError(ANSWER_TOO_LARGE_TEXT, reason=ANSWER_TOO_LARGE)
    raise RunLabelUnavailableError(RUN_LABEL_UNAVAILABLE_TEXT.format(cause=cause), cause=cause)


class _Store(Protocol):
    """The statements both stores of the record answer alike (`store`, `run_reads_pg`)."""

    async def insert(self, rows: Sequence[dict[str, Any]]) -> None: ...

    async def begin_of(self, org: str, key: str) -> BeginRow | None: ...

    async def read_level(
        self, org: str, keys: Sequence[str], limit: int
    ) -> list[dict[str, Any]]: ...

    async def incomplete_of(self, org: str, keys: Sequence[str], limit: int) -> set[str]: ...

    async def parents_of(self, org: str, keys: Sequence[str], limit: int) -> list[str]: ...


def _reads() -> _Store:
    if pg.enabled():
        return run_reads_pg
    return store


async def family_of_run(org: str, run_id: str, *, fresh: bool = False) -> BeginRow | None:
    """The run's earliest begin row, which names its family; None for a run with none.
    Kept as `_families` says; `fresh` reads past it. Raises `RunReadsUnavailable`."""
    key = (org, labels.run_key(run_id))
    if not fresh:
        held = _families.get(key, MISS)
        if held is not MISS:
            return held
    generation = _families.generation
    found: BeginRow | None = await _reads().begin_of(org, key[1])
    ttl = None if found is not None else _NO_BEGIN_TTL_S
    _families.put(key, found, ttl_s=ttl, generation=generation)
    return found


async def begin(
    org: str, run_id: str, p: Principal, ident: Ident | None = None, *, parent: str = ""
) -> None:
    """Write the run's begin row, which names its family, and with `parent` the row that
    links it to the run it continues, in one waited insert. Only an id no other family can
    hold (a server-made one) takes both at once: any other is linked once its begin row
    read back is its family's (`link_parent`)."""
    ident = ident or Ident(actor=p.subject)
    key = labels.run_key(run_id)
    rows = [_row(org, key, BEGIN, "", 0, "", p, ident)]
    if parent:
        rows.append(_row(org, key, PARENT, labels.run_key(parent), 0, "", p, ident))
    await _reads().insert(rows)
    _families.pop((org, key))


async def link_parent(org: str, run_id: str, parent: str, p: Principal, ident: Ident) -> None:
    """Write the row that links a run to the run it continues, in one waited insert. The
    chain reads take a `parent` row whoever wrote it, so it waits until the run's begin row
    read back names `p`'s family: under another family's run it would make that run
    continue `parent`."""
    key, linked = labels.run_key(run_id), labels.run_key(parent)
    await _reads().insert([_row(org, key, PARENT, linked, 0, "", p, ident)])


async def reads_of(org: str, key: str, *, chain: bool = True) -> RunReads:
    """A run's record: its begin row, every namespace it and the runs it continues read,
    and whether any of them lost reads. Follows `parent` rows up to `PARENT_CHAIN_MAX`
    runs, each once; a chain that holds more, grown past the limit after its links were
    checked (a run it continues took a parent later), reads as truncated. Raises
    `RunReadsUnavailable`."""
    begin_row, walked = await asyncio.gather(
        _reads().begin_of(org, key), marked_reads(org, key, chain=chain)
    )
    return replace(walked, begin=begin_row)


async def marked_reads(org: str, key: str, *, chain: bool = True) -> RunReads:
    """`label_reads` with the separate marker read `reads_of` adds, without the begin row:
    for a write that a run's lost reads refuse. Raises `RunReadsUnavailable`."""
    walked = await label_reads(org, key, chain=chain)
    marked = await _reads().incomplete_of(org, walked.chain, PARENT_CHAIN_MAX + 1)
    return replace(walked, incomplete=walked.incomplete or bool(marked))


async def label_reads(org: str, key: str, *, chain: bool = True) -> RunReads:
    """The reads of a run and the runs it continues, as a write's label takes them: one
    statement for each level of the chain, without the begin row and the separate marker
    read `reads_of` adds (`begin` is None, and `incomplete` says only what the levels'
    rows say). Raises `RunReadsUnavailable`."""
    reads = _reads()
    level = await reads.read_level(org, [key], READS_MAX + 1)
    chain_keys = [key]
    held = {key}
    entries: set[str] = set()
    audiences: set[str] = set()
    incomplete = truncated = False
    while True:
        if len(level) > READS_MAX:
            truncated, level = True, level[:READS_MAX]
        parents: list[str] = []
        for r in level:
            kind = str(r["kind"])
            if kind == READ:
                entries.add(entry_text(ServedEntry(str(r["namespace"]), int(r["incarnation"]))))
                audiences.add(str(r["audience"]))
            elif kind == INCOMPLETE:
                incomplete = True
            elif kind == PARENT and str(r["namespace"]) not in held:
                held.add(str(r["namespace"]))
                parents.append(str(r["namespace"]))
        if not chain or not parents:
            break
        room = PARENT_CHAIN_MAX - len(chain_keys)
        if len(parents) > room:
            truncated, parents = True, parents[:room]
            if not parents:
                break
        chain_keys += parents
        level = await reads.read_level(org, parents, READS_MAX + 1)
    return RunReads(
        run_key=key,
        begin=None,
        entries=frozenset(entries),
        audiences=frozenset(audiences),
        chain=tuple(chain_keys),
        recorded=bool(entries),
        incomplete=incomplete,
        truncated=truncated,
    )


async def chain_of(org: str, key: str, *, parent: str = "") -> tuple[str, ...]:
    """The run keys of a run's chain, read from the `parent` rows alone: the run and every
    run it continues, at any depth, each once; with `parent`, the chain once the run
    continues that run too. Stops one past `PARENT_CHAIN_MAX`, so a chain over the limit
    shows. Raises `RunReadsUnavailable`."""
    reads = _reads()
    most = PARENT_CHAIN_MAX + 1
    chain = list(dict.fromkeys(k for k in (key, parent) if k))
    level = list(chain)
    while level and len(chain) < most:
        found = await reads.parents_of(org, level, most)
        level = [k for k in dict.fromkeys(found) if k not in chain][: most - len(chain)]
        chain += level
    return tuple(chain)


DERIVATION_UNKNOWN_TEXT: Final = (
    "derived_from_run names no run this writer may cite: none recorded in this org within "
    "run_reads_retention_days, a run of another writer that has not registered this one "
    "as its companion writer, or another writer's run that recorded no read."
)


async def cited(org: str, run_id: str, p: Principal, *, marked: bool = False) -> RunReads:
    """The record of the run a write cites (`derived_from_run`), with the runs it continues
    and its begin row; with `marked`, its markers too (`marked_reads`), for a write that a
    run's lost reads refuse. Raises `DerivationUnknownError`, in one text for every case,
    for a run with no begin row in this org, one begun before the record's retention, one
    of another family whose bot has not named the writer its companion writer, and one of
    another family that recorded no read, in it or a run it continues
    (`_citable`); `RunReadsUnavailable` when the record cannot be read."""
    found = await _citable(org, run_id, p, marked=marked)
    if found is None:
        raise DerivationUnknownError(DERIVATION_UNKNOWN_TEXT)
    return found


async def _citable(org: str, run_id: str, p: Principal, *, marked: bool) -> RunReads | None:
    """`cited`'s record, or None for a run the writer may not cite."""
    b = await family_of_run(org, run_id)
    oldest = naive_utc_now() - timedelta(days=int(settings.run_reads_retention_days))
    if b is None or to_naive_utc(b.began_at) < oldest:
        return None
    own = b.family == p.family
    if not own and not await companion_of(org, b.family, p.family):
        return None
    read = marked_reads if marked else label_reads
    found = replace(await read(org, labels.run_key(run_id), chain=True), begin=b)
    # Only the writer's own run that read nothing declares content from outside Loom
    # (`labels.compute`). Another bot's run is cited for its reads: one with none would
    # store the write as outside content on that bot's empty record.
    return found if own or found.recorded else None


async def companion_of(org: str, parent_family: str, child_family: str) -> bool:
    """Whether the parent run's bot names the child's bot as its companion writer, read
    from the bot's row, never a cache. Raises `RunReadsUnavailable` when the row cannot be
    read: a link is never decided without it."""
    name = labels.bot_name_of(parent_family)
    if not name:
        return False
    try:
        row = await machines.get(name)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e
    if row is None or row["org"] != org or not row.get("companion_writer"):
        return False
    return machines.subject(str(row["companion_writer"])) == child_family


async def durability_shape() -> str | None:
    """How the record is stored (`store.Shape`), read at most once an hour; `postgres`
    under the Postgres authority, None when it cannot be read, which is kept as long."""
    global _shape
    if pg.enabled():
        return "postgres"
    now = time.monotonic()
    if _shape is not None and now - _shape[0] < _SHAPE_TTL_S:
        return _shape[1]
    found: str | None
    try:
        found = await store.replica_shape()
    except Exception as e:  # noqa: BLE001 — Health never fails on a probe
        log.debug("run record shape not read: %s", type(e).__name__)
        found = None
    _shape = (now, found)
    return found
