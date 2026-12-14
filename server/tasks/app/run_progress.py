"""A run's live state and its story: `run.progress`, the state rows `run.begin` and
`run.complete` write, and what `run.get` shows of the run beside its row (its state, its
change summary and requirements, and the decisions recorded under its id).

`loom.run_state` holds one row per run begun with run.begin; every write reads the row it
builds on under `own_write_reads()` and takes an explicit version
(docs/architecture/run-coordination.md#the-version-rule): a begin and a client's close take
the clock, or more when a report built from the row they read could stand above it, and a
report and the idle close take the version they read plus one (plus the signal gap for a
report), so a late report never undoes a begin or a close. The run's status always comes
from its `agent_runs` row, which a build that predates `run_state` still writes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Mapping
from datetime import datetime
from typing import Any, TypedDict

from pydantic import TypeAdapter, ValidationError

from server.code.app.call_identity import own_actor_spellings
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_ms, to_naive_utc
from server.memory.api.models_decision import DecisionRow
from server.memory.app.decision import decisions_for_runs
from server.memory.app.provenance import label_actor
from server.memory.domain.provenance import source_class_for
from server.memory.domain.trust import HUMAN_PREFIX
from server.observability import degradations, metrics
from server.observability.run_context import clean_run_id
from server.settings import settings
from server.tasks.api.models_run import (
    RequirementView,
    RunBeginInput,
    RunGetInput,
    RunProgressInput,
    RunProgressOutput,
    RunStateView,
    RunSummary,
)
from server.tasks.app import repo_ref, run_text
from server.tasks.app.common import _readable
from server.tasks.app.run import _iso, _parse_metadata
from server.tasks.app.run_resolve import refuse_reserved, resolve_run
from server.tasks.domain.run_states import (
    BRANCH_CHARS,
    DOING_CHARS,
    LAST_ACTION_CHARS,
    STATE_FIELDS,
    TASK_ID_CHARS,
    StateFacts,
    Waits,
    known_presence,
    known_waiting,
    lifecycle_version,
    merge_progress,
    state_of,
    state_writer_ok,
)
from server.tasks.domain.run_text import clean
from server.tasks.domain.session_runs import is_reserved_run_id
from server.tasks.store import repo as task_repo
from server.tasks.store import run_state as state_store
from server.tasks.store.rows import RunLedgerRow, RunStateRow

log = logging.getLogger(__name__)

# What a run's state carries before its client reports any: a begin or a seed starts here.
_NO_LIVE_STATE: RunStateRow = {
    "repo_id": "",
    "repo_name": "",
    "branch": "",
    "head_sha": "",
    "base_commit": "",
    "task_id": "",
    "task_inbox": "",
    "turn_open": None,
    "turn_changed_at": None,
    "waiting": "",
    "waiting_since": None,
    "signal_seq": 0,
    "live_signal_at": None,
    "doing": "",
    "last_action": "",
}
# The bounds `run_text.clean` cuts each reported text to; a text is also checked against
# the namespace's blacklist (`run_text.masked`).
_TEXT_LIMITS = {"doing": DOING_CHARS, "last_action": LAST_ACTION_CHARS}
# The bounds of the names a run reports, cleaned as its texts are but never emptied by
# the blacklist: a run without its branch or task is a run nobody can place.
_NAME_LIMITS = {"branch": BRANCH_CHARS, "task_id": TASK_ID_CHARS}


async def handle_run_progress(input: RunProgressInput) -> RunProgressOutput:
    """Record what the run reports about its live state. Fields are accepted on an active
    run from its own person, or from any writer for a service run; the rest are named in
    `skipped`. A run begun before its namespace's server wrote live state gets its row
    from the report (the first writer owns it)."""
    org, ns, run_id = input.org, input.namespace, clean_run_id(input.run_id)
    # Before the gather, so a reserved id reads no live state either.
    refuse_reserved(run_id)
    ch = get_client()
    with own_write_reads():
        run, stored = await asyncio.gather(
            resolve_run(org, ns, run_id),
            state_store.fetch_state(ch, org, ns, run_id),
            return_exceptions=True,
        )
    # Both reads have ended: a run the caller cannot reach answers as missing before a
    # failed state read.
    if isinstance(run, BaseException):
        raise run
    if isinstance(stored, BaseException):
        raise stored
    reported = {f: v for f in STATE_FIELDS if (v := getattr(input, f)) is not None}
    out = RunProgressOutput(run_id=run_id)
    if stored is not None:
        out.live_signal_at = _iso(stored.get("live_signal_at"))
    if not reported:
        return out
    status = str(run.get("status") or "")
    refusal = await _refusal(org, status, stored)
    metrics.record_run_progress(part="state", accepted=not refusal)
    if refusal:
        out.skipped = [f"{f}: {refusal}" for f in reported]
        return out
    now = naive_utc_now_ms()
    base = stored if stored is not None else _seed(run, now)
    changes, out.skipped = await _changes(org, ns, reported, base)
    row, older = merge_progress(base, changes, now, signal_seq=input.signal_seq)
    row["status"] = status
    await state_store.insert_state(ch, row)
    out.skipped += older
    out.state_recorded = True
    out.live_signal_at = _iso(row.get("live_signal_at"))
    return out


async def _refusal(org: str, status: str, stored: RunStateRow | None) -> str:
    """Why the run's state is not the caller's to report ('' when it is): a closed run,
    or another person's run."""
    if status != "active":
        return f"run is {status}"
    if stored is None:
        return ""  # a run begun before live state: the first writer owns it
    return "" if await _writes_state(org, stored) else "not the run's person"


async def _writes_state(org: str, stored: RunStateRow) -> bool:
    """Whether the caller may set the live state of the run whose row is `stored`
    (`state_writer_ok`). The caller's spellings are read only when the caller is not the
    run's principal and that principal is a person."""
    caller, run_actor = label_actor(), str(stored.get("actor") or "")
    spellings: list[str] = []
    if caller != run_actor and run_actor.startswith(HUMAN_PREFIX):
        spellings = await own_actor_spellings(org)
    return state_writer_ok(caller, run_actor, spellings)


async def _changes(
    org: str, ns: str, reported: Mapping[str, Any], stored: RunStateRow
) -> tuple[dict[str, Any], list[str]]:
    """The run_state columns a report sets, and the fields it leaves out: texts cleaned and
    checked against the blacklist, names cleaned, the repository resolved while the run
    has none, and the task's inbox read when the task changes."""
    changes = {f: v for f, v in reported.items() if f not in _TEXT_LIMITS and f != "repo"}
    texts = {f: (str(reported[f]), limit) for f, limit in _TEXT_LIMITS.items() if f in reported}
    cleaned, skipped = await run_text.masked(org, ns, texts)
    changes |= cleaned
    changes |= {
        f: clean(str(changes[f]), limit) for f, limit in _NAME_LIMITS.items() if f in changes
    }
    for sha in ("head_sha", "base_commit"):
        if sha in changes:
            changes[sha] = str(changes[sha]).lower()
    if "repo" in reported:
        if stored.get("repo_id"):
            skipped.append("repo: run already has a repository")
        else:
            ref = await repo_ref.resolve(org, str(reported["repo"]))
            changes |= {"repo_id": ref.repo_id, "repo_name": ref.name}
    if "task_id" in changes and changes["task_id"] != stored.get("task_id"):
        changes["task_inbox"] = await task_inbox_of(org, str(changes["task_id"]))
    return changes, skipped


def _seed(row: RunLedgerRow, now: datetime) -> RunStateRow:
    """The state row of a run begun before live state was written (by an older build, or
    before the migration), built from its run row. Presence stays off, since the run's
    client never chose, and the first writer owns it. Its version starts at 0, so the
    report writes it at 1 plus the signal gap: any begin or close, which takes the clock,
    stands above it."""
    return {
        **_identity(row),
        "actor": label_actor(),
        "source_class": source_class_for(default="observed"),
        "client": str(row.get("environment") or "")[:64],
        "status": str(row.get("status") or "active"),
        "closed_at": None,
        "presence": "off",
        **_NO_LIVE_STATE,
        "last_activity_at": now,
        "started_at": row.get("started_at") or now,
        "updated_at": now,
        "version": 0,
    }


def _identity(row: RunLedgerRow) -> RunStateRow:
    """The run's identity tuple, from its `agent_runs` row: every state row carries it, so
    a session or user erasure finds it."""
    return {
        "org": str(row["org"]),
        "namespace": str(row["namespace"]),
        "agent": str(row.get("agent") or ""),
        "user_id": str(row.get("user_id") or "-"),
        "session_id": str(row.get("session_id") or "-"),
        "run_id": str(row["run_id"]),
    }


async def task_inbox_of(org: str, task_id: str) -> str:
    """The inbox of the Loom task `task_id` names, when the caller may read it; '' for any
    other id, a task the caller may not read, and a failed read."""
    if not task_repo.is_uuid(task_id):
        return ""
    try:
        task = await task_repo.fetch_task(org, task_id)
        return str(task["inbox"]) if task is not None and await _readable(task) else ""
    except Exception as e:  # noqa: BLE001 — the run's state is written without its task's inbox
        degradations.partial("run_state", "task_unread", e)
        return ""


async def write_begin_state(
    ch: Any, input: RunBeginInput, row: RunLedgerRow, existing: RunLedgerRow | None
) -> None:
    """Write the live-state row of the run `row` opens, active again at
    `lifecycle_version`. A re-begin is a retry, so the stored reported fields carry; what
    the begin names replaces them only when the caller may set the run's state, and
    another writer's begin re-opens the run without touching its person's state or
    presence choice. `existing` is the run row the begin read: without one there is no
    state row to carry. An MCP session's run and a curator's get none."""
    run_id = str(row["run_id"])
    if is_reserved_run_id(run_id):
        return
    org = input.org
    stored: RunStateRow | None = None
    if existing is not None:
        # A new run row has no state row to read: the clock version this write takes
        # stands above any row an erased or expired run left behind.
        with own_write_reads():
            stored = await state_store.fetch_state(ch, org, input.namespace, run_id)
    prior: Mapping[str, Any] = stored or {}
    off_record = bool(_parse_metadata(row.get("metadata")).get("off_record"))
    if stored is not None and not await _writes_state(org, stored):
        # Another writer's begin: the run opens again, and its person's state stays theirs.
        presence = "off" if off_record else known_presence(stored.get("presence"))
        await state_store.insert_state(
            ch, {**stored, **_reopened(row, stored), "presence": presence}
        )
        return
    # Read only what the begin changes: a task other than the stored one, and the
    # repository while the run has none, as a report takes it, so a reference that
    # resolves to less (an unreadable registry) never erases a known one.
    task_id = clean(input.task_id, TASK_ID_CHARS)
    repo = "" if prior.get("repo_id") else input.repo.strip()
    task = "" if task_id == prior.get("task_id") else task_id
    ref, inbox = await asyncio.gather(repo_ref.resolve(org, repo), task_inbox_of(org, task))
    state: dict[str, Any] = {
        **_NO_LIVE_STATE,
        **{c: prior[c] for c in _NO_LIVE_STATE if c in prior},
        **_reopened(row, prior),
        # The first begin owns the run.
        "actor": str(prior.get("actor") or "") or label_actor(),
        "source_class": source_class_for(default="observed"),
        "client": (input.environment or input.consumer)[:64],
        # A begin that sends no choice keeps the stored one, and a run no begin chose for
        # stays off: a client that never asked its person publishes nothing.
        "presence": "off"
        if off_record
        else input.presence or known_presence(prior.get("presence")),
    }
    if repo:
        state |= {"repo_id": ref.repo_id, "repo_name": ref.name}
    if input.branch:
        state["branch"] = clean(input.branch, BRANCH_CHARS)
    for field in ("head_sha", "base_commit"):
        if value := getattr(input, field):
            state[field] = value.lower()
    if task:
        state |= {"task_id": task, "task_inbox": inbox}
    await state_store.insert_state(ch, state)


def _reopened(row: RunLedgerRow, prior: Mapping[str, Any]) -> dict[str, Any]:
    """The columns every begin sets over the stored row `prior`: the run row's identity,
    active, and a version that takes the clock and stands above every report built from
    `prior` (`lifecycle_version`)."""
    now = naive_utc_now_ms()
    last = to_naive_utc(prior.get("last_activity_at"))
    return {
        **_identity(row),
        "status": "active",
        "closed_at": None,
        "last_activity_at": max(last, now) if last else now,
        "started_at": row["started_at"],
        "updated_at": now,
        "version": lifecycle_version(int(prior.get("version") or 0), time.time_ns()),
    }


async def write_close_state(
    ch: Any, existing: RunLedgerRow, status: str, *, idle_since: datetime | None = None
) -> None:
    """Close the run's live state with its run row (`_closed`). Nothing for a run with no
    state row (begun by an older build). The idle close passes `idle_since`, the start of
    the idle window it judged the run in, and leaves a row written since alone: a begin
    or report that landed after the sweep's judgement keeps the run's state open. Best
    effort: by now the close has credited the run's usage, and every reader takes the
    status from the run row, so a failed write is noted and the close stands."""
    run_id = str(existing["run_id"])
    if is_reserved_run_id(run_id):
        return
    try:
        with own_write_reads():
            stored = await state_store.fetch_state(
                ch, str(existing["org"]), str(existing["namespace"]), run_id
            )
        if stored is None or _written_since(stored, idle_since):
            return
        await state_store.insert_state(ch, _closed(stored, status, idle=idle_since is not None))
    except Exception as e:  # noqa: BLE001 — the run row's close stands; readers take its status
        degradations.partial("run_state", "close_unwritten", e)


def _written_since(stored: RunStateRow, since: datetime | None) -> bool:
    """Whether `stored` was written at `since` or later; never without a `since`."""
    updated = to_naive_utc(stored.get("updated_at"))
    return since is not None and updated is not None and updated >= since


def _closed(stored: RunStateRow, status: str, *, idle: bool) -> dict[str, Any]:
    """`stored` closed with `status`: no open turn or wait. A client's close takes
    `lifecycle_version`; the idle close, which judges a row it read, takes the stored
    version + 1, so a begin that lands after its read stands."""
    now = naive_utc_now_ms()
    closed: dict[str, Any] = {
        **stored,
        "status": status,
        "closed_at": now,
        "waiting": "",
        "waiting_since": None,
        "updated_at": now,
    }
    if stored.get("turn_open") is not None:
        closed["turn_open"] = False
    version = int(stored.get("version") or 0)
    closed["version"] = version + 1 if idle else lifecycle_version(version, time.time_ns())
    return closed


async def state_view(ch: Any, existing: RunLedgerRow) -> tuple[RunStateView | None, bool]:
    """The live state `run.get` shows for the run `existing`, and whether the run is the
    caller's own. None for a run with no live state (an MCP session's, a curator's); a run
    with no state row reads from its run row alone."""
    org, ns, run_id = str(existing["org"]), str(existing["namespace"]), str(existing["run_id"])
    if is_reserved_run_id(run_id):
        return None, False
    stored: RunStateRow = await state_store.fetch_state(ch, org, ns, run_id) or {}
    label, reason, since = state_of(
        _facts(existing, stored),
        (),
        Waits(),
        naive_utc_now_ms(),
        idle_s=settings.run_stuck_idle_seconds,
        streak_n=settings.run_stuck_fail_streak,
    )
    actor = str(stored.get("actor") or "")
    view = RunStateView(
        state=label,
        reason=reason,
        state_since=_iso(since),
        repo=str(stored.get("repo_name") or ""),
        repo_id=str(stored.get("repo_id") or ""),
        branch=str(stored.get("branch") or ""),
        head_sha=str(stored.get("head_sha") or ""),
        base_commit=str(stored.get("base_commit") or ""),
        task_id=str(stored.get("task_id") or ""),
        turn_open=stored.get("turn_open"),
        waiting=known_waiting(stored.get("waiting")),
        waiting_since=_iso(stored.get("waiting_since")),
        live_signal_at=_iso(stored.get("live_signal_at")),
        last_activity_at=_iso(stored.get("last_activity_at") or existing.get("started_at")),
        doing=str(stored.get("doing") or ""),
        last_action=str(stored.get("last_action") or ""),
        presence=known_presence(stored.get("presence")),
        client=str(stored.get("client") or existing.get("environment") or ""),
        actor=actor,
    )
    return view, await _own(org, actor)


def _facts(run: RunLedgerRow, stored: RunStateRow) -> StateFacts:
    """What `state_of` reads: the run row's status (the truth) and the state row's
    reports, unknown stored values read as their safe default."""
    started = to_naive_utc(run["started_at"])
    return StateFacts(
        status=str(run.get("status") or "active"),
        started_at=started,
        closed_at=to_naive_utc(stored.get("closed_at") or run.get("completed_at")),
        turn_open=stored.get("turn_open"),
        turn_changed_at=to_naive_utc(stored.get("turn_changed_at")),
        waiting=known_waiting(stored.get("waiting")),
        waiting_since=to_naive_utc(stored.get("waiting_since")),
        live_signal_at=to_naive_utc(stored.get("live_signal_at")),
        last_activity_at=to_naive_utc(stored.get("last_activity_at")) or started,
    )


async def _own(org: str, actor: str) -> bool:
    """Whether the run's principal `actor` is one of the caller's spellings; never with
    no auth, where every caller is `-`."""
    if not actor or actor == "-":
        return False
    if actor == label_actor():
        return True
    return actor.startswith(HUMAN_PREFIX) and actor in await own_actor_spellings(org)


# The decisions run.get lists for a run, newest first.
RUN_DECISIONS = 50

_SUMMARY = TypeAdapter(RunSummary | None)
_REQUIREMENTS = TypeAdapter(list[RequirementView])


class RunStory(TypedDict):
    """The `run.get` fields `run_story` answers."""

    summary: RunSummary | None
    requirements: list[RequirementView]
    decisions: list[DecisionRow]
    state: RunStateView | None
    own: bool


def _stored[T](adapter: TypeAdapter[T], stored: object, empty: T) -> T:
    """The JSON column value `stored` read through `adapter`; `empty` for '' and for a
    value that does not parse, so a malformed row never fails the read."""
    if not stored:
        return empty
    try:
        return adapter.validate_json(str(stored))
    except ValidationError:
        return empty


async def _optional[T](part: str, read: Awaitable[T], empty: T) -> T:
    """`read`'s answer, or `empty` noted as `<part>_failed` when it fails."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — an optional part never fails run.get
        log.warning("run.get: the run's %s could not be read: %s", part, e)
        degradations.partial("run_get", f"{part}_failed", e)
        return empty


async def _decisions(input: RunGetInput) -> list[DecisionRow]:
    found = await decisions_for_runs(
        input.org, input.namespace, [input.run_id], per_run=RUN_DECISIONS
    )
    return found.get(input.run_id, [])


async def run_story(ch: Any, run: RunLedgerRow, input: RunGetInput) -> RunStory:
    """The summary and requirements the run's row `run` stores, the decisions recorded
    under its id (empty when they cannot be read), its live state and whether it is the
    caller's own; the decisions and the state are read concurrently, and either answers
    empty when it cannot be read."""
    decisions, (state, own) = await asyncio.gather(
        _optional("decisions", _decisions(input), []),
        _optional("state", state_view(ch, run), (None, False)),
    )
    return {
        "summary": _stored(_SUMMARY, run.get("summary"), None),
        "requirements": _stored(_REQUIREMENTS, run.get("requirements"), []),
        "decisions": decisions,
        "state": state,
        "own": own,
    }
