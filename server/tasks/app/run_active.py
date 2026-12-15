"""`run.active`: the active runs of the namespaces a caller reads, each with the state
computed from its live state, its run row and its checks, the caller's own runs first.

One read of `loom.run_state` by the namespaces' key prefix answers the candidate rows,
newest activity first. With `pr_number`, the candidates are instead the runs linked to
that pull request (`run_links.for_prs`) in every namespace the caller reads, and their
live-state rows are read by run. Two sliced reads follow, side by side: `agent_runs`
gives each run's status (the truth for open or closed, which a build that predates live
state writes alone), start, goal and working directory, and `run_checks` the check
summaries that the state and the row show. No statement reads `loom.agent_events`.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter

from server.auth.authz import row_in_scope
from server.code.app import run_links
from server.code.app.call_identity import own_actor_spellings
from server.core.ch import get_client
from server.core.datetimes import iso_utc_ms, naive_utc_now_ms
from server.core.errors import OneRepoRequiredError, ValidationError
from server.knowledge.app.readable import readable_subset
from server.memory.domain.trust import fold_principal
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.models_run import ActiveRun, RunActiveInput, RunActiveOutput
from server.tasks.app import repo_ref
from server.tasks.app.run_progress import state_facts
from server.tasks.domain.repo_ref import NO_REPO, RepoRef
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
_SLICES_AT_ONCE = 4


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a call reads: its namespaces, the caller's spellings, the actors and
    repository ids it keeps, the repository of its pull request, and its idle window.
    `matches_none` when a filter can match no run: `mine` that leaves no actor, or
    repositories that name no id."""

    namespaces: list[str]
    own: frozenset[str]
    actors: list[str]
    repo_ids: list[str]
    idle_s: int
    matches_none: bool
    pr_repo: RepoRef = NO_REPO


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
        heads, checks = await _reads(input, rows)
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
    422, after the gate, for a pull request without exactly one repository, and for
    closed runs of more than a day without a task or a pull request."""
    if input.pr_number and len(input.repos) != 1:
        raise OneRepoRequiredError("name exactly one repository with pr_number")
    if input.closed_within_seconds > CLOSED_WITHIN_ANY and not (input.task_id or input.pr_number):
        raise ValidationError(
            f"closed_within_seconds above {CLOSED_WITHIN_ANY} needs task_id or pr_number"
        )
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
        pr_repo=refs[0] if input.pr_number else NO_REPO,
    )


async def _rows(input: RunActiveInput, plan: _Plan) -> tuple[list[RunStateRow], bool]:
    """The candidate live-state rows, newest activity first, and whether more matched
    than one call reads."""
    if input.pr_number:
        return await _linked_rows(input, plan), False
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


async def _linked_rows(input: RunActiveInput, plan: _Plan) -> list[RunStateRow]:
    """The live-state rows of the runs linked to pull request `pr_number` of the call's
    one repository, in every namespace the caller reads, read by run whatever their
    status; a run whose row has expired is built from its links (`_from_links`). The
    task, client and actor filters apply as the fleet read binds them. A run in a
    namespace the caller may not read is left out and not counted. Of a repository whose
    code namespace the caller may not read, only the runs that named the pull request
    themselves are linked to it: the resolver links the others from that repository's PR
    history, which would tell the caller its pull requests, as `run.get` keeps from it."""
    org, repo = input.org, plan.pr_repo
    links, code_ns = await asyncio.gather(
        run_links.for_prs(org, repo.repo_id, [input.pr_number]),
        repo_ref.readable_code_namespace(org, repo.repo_id, noted_as="run_active"),
    )
    if not code_ns:
        links = [link for link in links if link["link_source"] == "explicit"]
    spaces = sorted({str(link["namespace"]) for link in links})
    verdicts = await asyncio.gather(*(row_in_scope(org, ns, Role.VIEWER) for ns in spaces))
    readable = {ns for ns, ok in zip(spaces, verdicts, strict=True) if ok}
    linked = {_pair(link): link for link in links if link["namespace"] in readable}
    if not linked:
        return []
    states = await state_store.states_of(get_client(), org, list(linked))
    stored = {_pair(row): row for row in states}
    rows = [stored.get(pair) or _from_links(link, repo) for pair, link in linked.items()]
    return [row for row in rows if _passes_filters(row, input, plan)]


def _from_links(link: Mapping[str, Any], repo: RepoRef) -> RunStateRow:
    """The live-state row of a linked run that has none, in the pull request's
    repository: its person and client as its links on the pull request hold them. Its
    run row gives its identity, status and times; it has no live signal."""
    return {
        "namespace": str(link["namespace"]),
        "run_id": str(link["run_id"]),
        "actor": str(link.get("link_actor") or ""),
        "client": str(link.get("link_client") or ""),
        "repo_id": repo.repo_id,
        "repo_name": repo.name,
    }


def _passes_filters(row: RunStateRow, input: RunActiveInput, plan: _Plan) -> bool:
    """Whether a linked run passes the task, client and actor filters `namespace_states`
    binds, compared as that read compares them."""
    return (
        (not input.task_id or row.get("task_id") == input.task_id)
        and (not input.clients or row.get("client") in input.clients)
        and (not plan.actors or row.get("actor") in plan.actors)
    )


async def _reads(
    input: RunActiveInput, rows: Sequence[RunStateRow]
) -> tuple[dict[Pair, dict[str, Any]], dict[Pair, list[CheckSummary]]]:
    """Each row's run row head, by `(namespace, run_id)`, with the run's identity for the
    runs of a pull request, and the check summaries of the rows whose state or display
    reads them: the runs that reported live state, and the closed ones. An active run
    with no live state reads `unknown` whatever its checks."""
    ch, org = get_client(), input.org
    checked = [_pair(r) for r in rows if r.get("live_signal_at") or r.get("status") != "active"]
    linked = bool(input.pr_number)
    heads, summaries = await asyncio.gather(
        runs_store.run_heads(
            ch,
            org,
            [_pair(r) for r in rows],
            columns=runs_store.LINKED_HEAD_COLUMNS if linked else runs_store.ACTIVE_HEAD_COLUMNS,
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
    kept = [_view(run, input.pr_number) for run in listed[: input.limit]]
    return kept, len(listed) > input.limit


def _in_window(facts: StateFacts, now: datetime, window_s: int) -> bool:
    """Whether a run is listed by its status: active, or closed within `window_s`
    seconds. A run its run row closed is judged by that close, whatever its live state
    says."""
    if facts.status not in CLOSED_STATUSES:
        return True
    closed = facts.closed_at
    return window_s > 0 and closed is not None and closed >= now - timedelta(seconds=window_s)


def _view(run: _Listed, pr_number: int) -> dict[str, Any]:
    """The `ActiveRun` of a run listed: its identity and live state, its goal, its state,
    its checks, whether it is the caller's own and, on the caller's own runs, its working
    directory; with `pr_number`, the pull request it is linked to. A run with no
    live-state row takes its identity from its run row."""
    stored, head, facts = run.stored, run.head, run.facts
    closed = facts.status in CLOSED_STATUSES
    return {
        "run_id": stored["run_id"],
        "namespace": stored["namespace"],
        "agent": stored.get("agent") or head.get("agent") or "",
        "client": stored.get("client") or head.get("environment") or "",
        "actor": stored.get("actor") or "",
        "user_id": stored.get("user_id") or head.get("user_id") or "-",
        "session_id": stored.get("session_id") or head.get("session_id") or "-",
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
        "pr_numbers": [pr_number] if pr_number else None,
    }


def _pair(row: Mapping[str, Any]) -> Pair:
    return str(row["namespace"]), str(row["run_id"])
