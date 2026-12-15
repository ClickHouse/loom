"""The runs linked to pull requests and direct pushes, as one caller may read them: the one
builder of a `LinkedRun`, which every code answer that lists a PR's runs calls.

A link row comes from `server.code.app.run_links` (`for_prs`, `direct_for_shas`): one row
a (PR, run), its source, person, client and presence already aggregated. A run is listed
whole to a reader of its namespace and left out for anyone else, uncounted on the wire.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import TypeAdapter, ValidationError

from server.auth.authz import row_in_scope
from server.core.ch import get_client
from server.core.datetimes import iso_utc_ms
from server.memory.app.decision import decisions_for_runs
from server.observability import degradations
from server.operations.base import Role
from server.tasks.api.models_run import LinkedRun, RunSummary
from server.tasks.domain.run_states import (
    CheckSummary,
    check_summaries,
    check_summary_views,
    requirement_views,
)
from server.tasks.store import run_checks as checks_store
from server.tasks.store import runs as runs_store

# Slices of a pair list read at once by the run and check reads.
_CONCURRENCY = 4  # not a setting: one request's fan-out; the ClickHouse pool bounds the total
_LINKED = TypeAdapter(list[LinkedRun])
_SUMMARY = TypeAdapter(RunSummary)


@dataclass(frozen=True, slots=True)
class LinkedViews:
    """The linked runs a caller may read, by PR number (0 for direct pushes), each a
    `LinkedRun` dump; how many linked runs were left out for the caller (telemetry,
    never on the wire); why a part is missing (`checks_unread`, `decisions_unread`,
    `decisions_cut`); and, by PR, how many runs the caller reads the per-PR and total
    bounds left out (a PR with none is absent)."""

    by_pr: dict[int, list[dict[str, Any]]]
    hidden: int
    causes: tuple[str, ...]
    left_out: Mapping[int, int] = field(default_factory=dict)


Pair = tuple[str, str]


async def readable_of(org: str, namespaces: Iterable[str]) -> set[str]:
    """The namespaces of `namespaces` whose runs the caller reads: the one rule that
    decides which linked runs a caller sees, checked once a distinct namespace."""
    spaces = sorted(set(namespaces))
    verdicts = await asyncio.gather(*(row_in_scope(org, ns, Role.VIEWER) for ns in spaces))
    return {ns for ns, ok in zip(spaces, verdicts, strict=True) if ok}


async def views_for_links(
    org: str,
    links: Sequence[Mapping[str, Any]],
    *,
    with_checks: bool = False,
    with_summary: bool = False,
    decisions_per_run: int = 0,
    decision_runs: int | None = None,
    per_pr: int = 5,
    most: int = 20,
) -> LinkedViews:
    """The runs `links` names that the caller reads, at most `per_pr` a PR and `most` in
    all, kept in (PR, namespace, run) order after the unreadable ones are left out, so an
    unreadable run never pushes a readable one out; each PR's runs ordered by start.
    `with_summary` adds each run's summary and requirements with their coverage,
    `with_checks` its check summaries, and `decisions_per_run` its newest decisions, for
    the first `decision_runs` runs (all when None). The run rows are required: a failed
    read raises. A failed optional read leaves its part out and names it in `causes`."""
    by_pair: dict[tuple[int, str, str], Mapping[str, Any]] = {}
    for link in links:
        by_pair.setdefault(
            (int(link["pr_number"]), str(link["namespace"]), str(link["run_id"])), link
        )
    readable = await readable_of(org, (ns for _, ns, _ in by_pair))
    kept = sorted(key for key in by_pair if key[1] in readable)
    full = _cut(kept, per_pr=per_pr, most=most)
    hidden = len(by_pair) - len(kept)
    left_out = Counter(pr for pr, _, _ in kept) - Counter(pr for pr, _, _ in full)
    if not full:
        return LinkedViews({}, hidden, (), left_out)
    pairs = list(dict.fromkeys((ns, rid) for _, ns, rid in full))
    ch, causes = get_client(), list[str]()
    heads = {
        (str(r["namespace"]), str(r["run_id"])): r
        for r in await runs_store.run_heads(ch, org, pairs, concurrency=_CONCURRENCY)
    }
    # None when the read failed: the runs then carry no `checks`, and no requirement
    # reads as covered.
    checks: dict[Pair, list[CheckSummary]] | None = {}
    if with_checks or with_summary:
        found = await _optional(
            "checks_unread",
            causes,
            checks_store.summaries(ch, org, pairs, concurrency=_CONCURRENCY),
            None,
        )
        checks = None if found is None else check_summaries(found)
    decisions: dict[Pair, list[Any]] = {}
    if decisions_per_run > 0:
        decisions = await _decisions(org, pairs, decisions_per_run, decision_runs, causes)
    rows: list[dict[str, Any]] = []
    for pr, ns, rid in full:
        head = heads.get((ns, rid))
        if head is None:  # erased since it was linked
            continue
        rows.append(
            _view(
                pr,
                by_pair[(pr, ns, rid)],
                head,
                None if checks is None else checks.get((ns, rid), []),
                decisions.get((ns, rid)),
                with_checks=with_checks,
                with_summary=with_summary,
            )
        )
    rows.sort(key=lambda r: (r["pr_number"], r["started_at"]))
    by_pr: dict[int, list[dict[str, Any]]] = {}
    for view in _LINKED.validate_python(rows):
        by_pr.setdefault(view.pr_number, []).append(view.model_dump(mode="json"))
    return LinkedViews(by_pr, hidden, tuple(causes), left_out)


def _cut(
    keys: Sequence[tuple[int, str, str]], *, per_pr: int, most: int
) -> list[tuple[int, str, str]]:
    """`keys`, in order, at most `per_pr` of one PR and `most` in all."""
    out: list[tuple[int, str, str]] = []
    taken: dict[int, int] = {}
    for key in keys:
        if len(out) >= most:
            break
        if taken.get(key[0], 0) < per_pr:
            taken[key[0]] = taken.get(key[0], 0) + 1
            out.append(key)
    return out


async def _optional[T](cause: str, causes: list[str], read: Awaitable[T], empty: T) -> T:
    """`read`'s answer, or `empty` with `cause` noted when it fails."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — the runs serve without this part
        degradations.partial("code_runs", cause, e)
        causes.append(cause)
        return empty


async def _decisions(
    org: str, pairs: Sequence[Pair], per_run: int, runs: int | None, causes: list[str]
) -> dict[Pair, list[Any]]:
    """The newest `per_run` decisions of each of the first `runs` of `pairs` (all when
    None), one read per namespace, the namespaces at once; `decisions_cut` when runs were
    left out. Empty when the reads fail (`decisions_unread`)."""
    read = list(pairs) if runs is None else list(pairs)[: max(runs, 0)]
    if len(read) < len(pairs):
        causes.append("decisions_cut")
    by_ns: dict[str, list[str]] = {}
    for ns, rid in read:
        by_ns.setdefault(ns, []).append(rid)
    spaces = sorted(by_ns)
    found = await _optional(
        "decisions_unread",
        causes,
        asyncio.gather(*(decisions_for_runs(org, ns, by_ns[ns], per_run=per_run) for ns in spaces)),
        None,
    )
    if found is None:
        return {}
    got = dict(zip(spaces, found, strict=True))
    return {(ns, rid): got[ns].get(rid, []) for ns, rid in read}


def _view(
    pr: int,
    link: Mapping[str, Any],
    head: Mapping[str, Any],
    checks: Sequence[CheckSummary] | None,
    decisions: list[Any] | None,
    *,
    with_checks: bool,
    with_summary: bool,
) -> dict[str, Any]:
    """One `LinkedRun` dict: the run's head row and its link's person, client and
    source; the parts the flags ask for, `checks` left out when they were not read."""
    view: dict[str, Any] = {
        "run_id": str(head["run_id"]),
        "namespace": str(head["namespace"]),
        "pr_number": pr,
        "agent": str(head.get("agent") or ""),
        "client": str(link.get("link_client") or head.get("environment") or ""),
        "started_by": str(link.get("link_actor") or ""),
        "started_at": iso_utc_ms(head.get("started_at")),
        "outcome": str(head.get("status") or ""),
        "link_source": str(link.get("link_source") or ""),
        "goal": str(head.get("goal_head") or ""),
    }
    if with_summary:
        view["summary"] = stored_summary(head.get("summary"))
        view["requirements"] = requirement_views(head.get("requirements"), checks or [])
    if with_checks and checks is not None:
        view["checks"] = check_summary_views(checks)
    if decisions is not None:
        view["decisions"] = decisions
    return view


def stored_summary(stored: object) -> RunSummary | None:
    """The summary a run's `summary` column holds; None for none and for one that does not
    parse, so a malformed row never fails the read."""
    if not stored:
        return None
    try:
        return _SUMMARY.validate_json(str(stored))
    except ValidationError:
        return None
