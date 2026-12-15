"""`run.active`: the active runs of the namespaces a caller reads, each with the state
computed from its live state, its run row and its checks, the caller's own runs first.

One read of `loom.run_state` by the namespaces' key prefix answers the candidate rows,
newest activity first. Two sliced reads follow, side by side: `agent_runs` gives each
run's status (the truth for open or closed, which a build that predates live state
writes alone), start, goal and working directory, and `run_checks` the check summaries
that the state and the row show. No statement reads `loom.agent_events`.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter

from server.code.app.call_identity import own_actor_spellings
from server.core.ch import get_client
from server.core.datetimes import iso_utc_ms, naive_utc_now_ms
from server.core.errors import ValidationError
from server.knowledge.app.readable import readable_subset
from server.memory.domain.trust import fold_principal
from server.observability import metrics
from server.settings import settings
from server.tasks.api.models_run import ActiveRun, RunActiveInput, RunActiveOutput
from server.tasks.app import repo_ref
from server.tasks.app.run_progress import state_facts
from server.tasks.domain.run_states import (
    CLOSED_STATUSES,
    CLOSED_WITHIN_ANY,
    STATE_ORDER,
    CheckSummary,
    Reason,
    StateFacts,
    StateLabel,
    Waits,
    check_summaries,
    check_summary_views,
    state_of,
)
from server.tasks.store import run_checks as checks_store
from server.tasks.store import run_state as state_store
from server.tasks.store import runs as runs_store
from server.tasks.store.rows import RunStateRow

type Pair = tuple[str, str]

# The answer's runs, built as dicts and validated once.
_RUNS = TypeAdapter(list[ActiveRun])
# The slices of a pairs read in flight at once.
_SLICES_AT_ONCE = 4  # not a setting: one request's fan-out; the ClickHouse pool bounds the total


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a call reads: its namespaces, the caller's spellings, the actors and
    repository ids it keeps, and its idle window. `matches_none` when a filter can match
    no run: `mine` that leaves no actor, or repositories that name no id."""

    namespaces: list[str]
    own: frozenset[str]
    actors: list[str]
    repo_ids: list[str]
    idle_s: int
    matches_none: bool


@dataclass(frozen=True, slots=True)
class _Listed:
    """A run that passes the call's filters, with its state and what its `ActiveRun` is
    built from once the cut to `limit` keeps it."""

    stored: RunStateRow
    head: Mapping[str, Any]
    facts: StateFacts
    summaries: Sequence[CheckSummary]
    label: StateLabel
    reason: Reason
    since: datetime
    own: bool


async def handle_run_active(input: RunActiveInput) -> RunActiveOutput:
    now = naive_utc_now_ms()
    plan = await _plan(input)
    runs: list[dict[str, Any]] = []
    truncated = False
    if not plan.matches_none:
        rows, truncated = await _rows(input, plan)
        heads, checks = await _reads(input.org, rows)
        runs, cut = _build(input, plan, rows, heads, checks, now)
        truncated = truncated or cut
    # Every run listed is one of a namespace the caller reads.
    metrics.record_run_active_rows(Counter(str(run["state"]) for run in runs), tier="full")
    return RunActiveOutput(
        runs=_RUNS.validate_python(runs),
        truncated=truncated,
        namespaces_read=plan.namespaces,
        generated_at=iso_utc_ms(now),
    )


async def _plan(input: RunActiveInput) -> _Plan:
    """The call's namespaces (its own and each named one the caller may read), the
    caller's spellings, the actors and repository ids it keeps, and its idle window.
    422 for closed runs of more than a day without a task, after the gate."""
    if input.closed_within_seconds > CLOSED_WITHIN_ANY and not input.task_id:
        raise ValidationError(f"closed_within_seconds above {CLOSED_WITHIN_ANY} needs task_id")
    namespaces, spellings, refs = await asyncio.gather(
        readable_subset(input.org, input.namespace, input.namespaces),
        own_actor_spellings(input.org),
        asyncio.gather(*(repo_ref.resolve(input.org, ref) for ref in input.repos)),
    )
    own = frozenset(spellings)
    actors = {fold_principal(actor) for actor in input.actors}
    if input.mine:
        actors = actors & own if actors else set(own)
    repo_ids = sorted({ref.repo_id for ref in refs if ref.repo_id})
    idle_s = input.stuck_idle_seconds
    return _Plan(
        namespaces=namespaces,
        own=own,
        actors=sorted(actors),
        repo_ids=repo_ids,
        idle_s=settings.run_stuck_idle_seconds if idle_s is None else idle_s,
        matches_none=(input.mine and not actors) or (bool(input.repos) and not repo_ids),
    )


async def _rows(input: RunActiveInput, plan: _Plan) -> tuple[list[RunStateRow], bool]:
    """The candidate live-state rows, newest activity first, and whether more matched
    than one call reads."""
    rows = await state_store.namespace_states(
        get_client(),
        input.org,
        plan.namespaces,
        closed_within_s=input.closed_within_seconds,
        task_id=input.task_id,
        clients=input.clients,
        actors=plan.actors,
        repo_ids=plan.repo_ids,
    )
    return rows[: state_store.FLEET_ROWS], len(rows) > state_store.FLEET_ROWS


async def _reads(
    org: str, rows: Sequence[RunStateRow]
) -> tuple[dict[Pair, dict[str, Any]], dict[Pair, list[CheckSummary]]]:
    """Each row's run row head, by `(namespace, run_id)`, and the check summaries of the
    rows whose state or display reads them: the runs that reported live state, and the
    closed ones. An active run with no live state reads `unknown` whatever its checks."""
    ch = get_client()
    checked = [_pair(r) for r in rows if r.get("live_signal_at") or r.get("status") != "active"]
    heads, summaries = await asyncio.gather(
        runs_store.run_heads(
            ch,
            org,
            [_pair(r) for r in rows],
            columns=runs_store.ACTIVE_HEAD_COLUMNS,
            concurrency=_SLICES_AT_ONCE,
        ),
        checks_store.summaries(ch, org, checked, concurrency=_SLICES_AT_ONCE),
    )
    return {_pair(head): head for head in heads}, check_summaries(summaries)


def _build(
    input: RunActiveInput,
    plan: _Plan,
    rows: Sequence[RunStateRow],
    heads: Mapping[Pair, Mapping[str, Any]],
    checks: Mapping[Pair, Sequence[CheckSummary]],
    now: datetime,
) -> tuple[list[dict[str, Any]], bool]:
    """The runs to list, sorted and cut to `limit`, and whether the cut left any out:
    each row whose run row remains (an erased run has none), with the status the run row
    holds, kept while active or closed inside the call's window, and in a state the call
    asks for. The caller's own runs come first, then each state group of `STATE_ORDER`,
    each by last activity, newest first. Only the runs the cut keeps are built."""
    listed: list[_Listed] = []
    for stored in rows:
        head = heads.get(_pair(stored))
        if head is None:
            continue
        facts = state_facts(head, stored)
        if not _in_window(facts, now, input.closed_within_seconds):
            continue
        summaries = checks.get(_pair(stored), [])
        label, reason, since = state_of(
            facts,
            summaries,
            Waits(),
            now,
            idle_s=plan.idle_s,
            streak_n=settings.run_stuck_fail_streak,
        )
        if input.states and label not in input.states:
            continue
        own = str(stored.get("actor") or "") in plan.own
        listed.append(
            _Listed(
                stored=stored,
                head=head,
                facts=facts,
                summaries=summaries,
                label=label,
                reason=reason,
                since=since,
                own=own,
            )
        )
    # Two stable sorts: newest activity first, then by group, which keeps that order.
    listed.sort(key=lambda run: run.facts.last_activity_at, reverse=True)
    listed.sort(key=lambda run: (0 if run.own else 1, STATE_ORDER[run.label]))
    return [_view(run) for run in listed[: input.limit]], len(listed) > input.limit


def _in_window(facts: StateFacts, now: datetime, window_s: int) -> bool:
    """Whether a run is listed by its status: active, or closed within `window_s`
    seconds. A run its run row closed is judged by that close, whatever its live state
    says."""
    if facts.status not in CLOSED_STATUSES:
        return True
    closed = facts.closed_at
    return window_s > 0 and closed is not None and closed >= now - timedelta(seconds=window_s)


def _view(run: _Listed) -> dict[str, Any]:
    """The `ActiveRun` of a run listed: its identity and live state, its goal, its state,
    its checks, whether it is the caller's own and, on the caller's own runs, its working
    directory."""
    stored, head, facts = run.stored, run.head, run.facts
    closed = facts.status in CLOSED_STATUSES
    return {
        "run_id": stored["run_id"],
        "namespace": stored["namespace"],
        "agent": stored.get("agent") or "",
        "client": stored.get("client") or head.get("environment") or "",
        "actor": stored.get("actor") or "",
        "user_id": stored.get("user_id") or "-",
        "session_id": stored.get("session_id") or "-",
        "repo": stored.get("repo_name") or "",
        "repo_id": stored.get("repo_id") or "",
        "branch": stored.get("branch") or "",
        "head_sha": stored.get("head_sha") or "",
        "task_id": stored.get("task_id") or "",
        "goal": head.get("goal_head") or "",
        "doing": stored.get("doing") or "",
        "last_action": stored.get("last_action") or "",
        "state": run.label,
        "reason": run.reason,
        "state_since": iso_utc_ms(run.since),
        "last_activity_at": iso_utc_ms(facts.last_activity_at),
        "started_at": iso_utc_ms(facts.started_at),
        "closed_at": iso_utc_ms(facts.closed_at) if closed else "",
        "checks": check_summary_views(run.summaries),
        "own": run.own,
        "cwd": (head.get("cwd") or None) if run.own else None,
    }


def _pair(row: Mapping[str, Any]) -> Pair:
    return str(row["namespace"]), str(row["run_id"])
