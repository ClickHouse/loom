"""When a memory kept for one session or one branch has ended.

A session row ends once its session lineage has had no run open for
`memory_session_scope_idle_seconds`: every run of the lineage's sessions that wrote one of
its rows is closed, and the last one ended that long ago. A run opened again in the
lineage serves its rows again. A branch row ends when a pull request from its branch
merged after the row was written, as the code namespace's PR history records it (only a
PR whose head branch is in the repository itself). Ending changes how a row is served and
labelled, never its content or history.

`branch_merged_at` is the only read an automatic surface makes (through the request's
line, `serve_line.current_serve_line`). The explicit reads label what ended:
`mark_ended` for memory.search, memory.list and `loom_search` with `include_scoped`;
`ended_filter` for memory.list's `applies="ended"`; `scoped_ended` for the weekly count a
startup pack carries. A read that fails ends nothing and notes the answer as partial
(`fact_scope_unverified`): it never fails the request.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.ttl_cache import MISS, TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_context import ScopedEnded
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.code_link_reads import code_namespace_for
from server.memory.app.provenance import session_owner, writer_actor
from server.memory.domain import fact_scope, served_label
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import current_request_repo
from server.memory.store import scope_ended as store
from server.memory.store.scope_ended import SessionRuns
from server.observability import degradations
from server.settings import settings

# The runs of a session and the merge of a branch, as last read: an ended label may lag a
# new run or a merge by this long.
_runs: TtlCache[tuple[str, str, str], SessionRuns | None] = TtlCache(
    60, name="memory.scope_ended_runs", maxsize=4096
)
_merged: TtlCache[tuple[str, str, str], datetime | None] = TtlCache(
    60, name="memory.scope_merged", maxsize=4096
)
# How many keys of ended rows the weekly count names.
_KEYS_SHOWN = 5


async def _session_runs(org: str, ns: str, sids: Iterable[str]) -> dict[str, SessionRuns]:
    """The runs of each session of `sids` that has any, read once a minute per session."""
    held = {sid: _runs.get((org, ns, sid), MISS) for sid in set(sids)}
    unread = [sid for sid, runs in held.items() if runs is MISS]
    if unread:
        read = await store.session_runs(org, ns, unread)
        for sid in unread:
            held[sid] = read.get(sid)
            _runs.put((org, ns, sid), held[sid])
    return {sid: runs for sid, runs in held.items() if runs is not None}


async def _merged_in(org: str, cns: str, branches: Iterable[str]) -> dict[str, datetime]:
    """When each of `branches` merged in the code namespace `cns`, for the merged ones,
    read once a minute per branch."""
    held = {b: _merged.get((org, cns, b), MISS) for b in set(branches)}
    unread = [b for b, at in held.items() if at is MISS]
    if unread:
        read = await store.merged_branches(org, cns, unread)
        for b in unread:
            held[b] = read.get(b)
            _merged.put((org, cns, b), held[b])
    return {b: at for b, at in held.items() if at is not None}


async def branch_merged_at(org: str, namespace: str, repo: str, branch: str) -> datetime | None:
    """When `branch` of the repository `repo` (10 hex digits) merged, as the PR history of
    its code namespace records it; None when it has not, or no code namespace indexes the
    repository, or the read failed (noted as partial)."""
    try:
        cns = code_namespace_for(org, namespace, [fact_scope.REPO_PREFIX + repo])
        return (await _merged_in(org, cns, [branch])).get(branch) if cns else None
    except Exception as e:  # noqa: BLE001 — an unread merge keeps the branch's rows served
        degradations.partial("memory", "fact_scope_unverified", e)
        return None


async def _merges(
    org: str, namespace: str, pairs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], datetime]:
    """(repo tag, branch tag) -> when that branch merged, for the merged ones: one read
    per code namespace."""
    # A row with no repository or no branch tag names no branch to look up.
    named = {
        (r, b) for r, b in pairs if r != fact_scope.REPO_PREFIX and b != fact_scope.BRANCH_PREFIX
    }
    cns_of: dict[str, str] = {}
    wanted: dict[str, set[str]] = {}
    for repo_tag, branch_tag in named:
        if repo_tag not in cns_of:
            cns_of[repo_tag] = code_namespace_for(org, namespace, [repo_tag])
        if cns_of[repo_tag]:
            wanted.setdefault(cns_of[repo_tag], set()).add(_branch(branch_tag))
    merged = {cns: await _merged_in(org, cns, branches) for cns, branches in wanted.items()}
    return {
        (repo_tag, branch_tag): at
        for repo_tag, branch_tag in named
        if cns_of[repo_tag] and (at := merged[cns_of[repo_tag]].get(_branch(branch_tag)))
    }


def _branch(branch_tag: str) -> str:
    return branch_tag.removeprefix(fact_scope.BRANCH_PREFIX)


async def _lineage_runs(
    org: str, ns: str, sids_by_lineage: Mapping[str, Iterable[str]]
) -> dict[str, list[tuple[str, SessionRuns]]]:
    """Each lineage's runs, by session: those of the lineage's own id and of every session
    in it that wrote a row read. One read for all."""
    members = {lineage: {lineage, *sids} for lineage, sids in sids_by_lineage.items()}
    runs = await _session_runs(org, ns, set().union(*members.values()))
    return {
        lineage: [(sid, runs[sid]) for sid in sorted(sids) if sid in runs]
        for lineage, sids in members.items()
    }


def _ended_at(runs: Sequence[tuple[str, SessionRuns]], now: datetime) -> datetime | None:
    """When a lineage with `runs` ended, if it has: it has runs, none is open, and the
    last one ended `memory_session_scope_idle_seconds` ago or longer."""
    if not runs or any(r.active for _, r in runs):
        return None
    ended = max(r.last_at for _, r in runs) + timedelta(
        seconds=settings.memory_session_scope_idle_seconds
    )
    return ended if ended <= now else None


def _goal(runs: Sequence[tuple[str, SessionRuns]], sid: str, lineage: str) -> str:
    """The goal a label may show for a row of the session `sid` in `lineage`, which has
    `runs`: the newest run's of that session, else of the lineage's first session, when
    that run is on the record and its user is in the caller's read scope; "" otherwise."""
    held = dict(runs)
    session = sid if sid in held else lineage
    run = held.get(session)
    if run is None or run.off_record:
        return ""
    return run.goal if row_in_read_scope(request_scope(), run.run_user, session) else ""


def _stored(item: Any) -> tuple[Sequence[str] | None, str, datetime | None]:
    """(tags, session id, written at) of a search hit or list entry; a search hit's tags
    are the stored ones its scope came from (`_scope_tags`), never its wire `tags`, and
    None when none were read."""
    if isinstance(item, _MemorySearchHit):
        tags: Sequence[str] | None = item._scope_tags
        session = item._row_identity[2] if item._row_identity else item.session_id
    else:
        tags, session = item.tags, item.session_id
    return tags, str(session or ""), parse_iso_dt(item.created_at)


async def mark_ended(
    org: str, namespace: str, items: Sequence[Any], line: ServeLine, *, op: str
) -> None:
    """Set `fact_scope_ended` on each session or branch item (search hits of `namespace`
    unless they name their own, or entries of its list) that is off `line` and has
    ended, and on a search hit the label that says so: `(session ended)`, `(branch <b>
    merged)`, or for a session that has not ended its day and goal. Reads nothing when no
    such item is off the line; at most one runs read per namespace and one merge read per
    code namespace."""
    sessions: dict[str, dict[str, list[tuple[Any, str]]]] = {}  # ns -> lineage -> items
    branches: dict[str, list[tuple[Any, tuple[str, str], datetime | None]]] = {}  # ns -> items
    for item in items:
        if item.fact_scope not in ("session", "branch"):
            continue
        tags, session, created_at = _stored(item)
        if tags is None or fact_scope.in_line(tags, session, line, created_at=created_at):
            continue
        ns = getattr(item, "namespace", "") or namespace
        sid = fact_scope.ascii_lower(session)
        if item.fact_scope == "session":
            lineage = fact_scope.lineage_of(tags, session)
            sessions.setdefault(ns, {}).setdefault(lineage, []).append((item, sid))
        else:
            branches.setdefault(ns, []).append((item, _branch_pair(tags), created_at))
    try:
        now = naive_utc_now()
        for ns, by_lineage in sessions.items():
            runs = await _lineage_runs(
                org, ns, {lin: {sid for _, sid in held} for lin, held in by_lineage.items()}
            )
            for lineage, held in by_lineage.items():
                ended = _ended_at(runs[lineage], now) is not None
                for item, sid in held:
                    _mark_session(item, ended=ended, goal=_goal(runs[lineage], sid, lineage))
        for ns, held_branches in branches.items():
            merges = await _merges(org, ns, {pair for _, pair, _ in held_branches})
            for item, pair, created_at in held_branches:
                merged = merges.get(pair)
                if merged and created_at and created_at <= merged:
                    item.fact_scope_ended = True
                    if isinstance(item, _MemorySearchHit):
                        item.fact_scope_label = served_label.scope_label(
                            "branch", here=False, branch=item.fact_branch, ended=True
                        )
    except Exception as e:  # noqa: BLE001 — an unread end leaves the rows labelled as not ended
        degradations.partial(op, "fact_scope_unverified", e)


def _mark_session(item: Any, *, ended: bool, goal: str) -> None:
    item.fact_scope_ended = ended
    if isinstance(item, _MemorySearchHit) and (ended or goal):
        item.fact_scope_label = served_label.scope_label(
            "session",
            here=False,
            ended=ended,
            written=served_label.written_day(parse_iso_dt(item.created_at)),
            goal=goal,
        )


async def ended_filter(
    org: str, namespace: str
) -> tuple[list[str], list[tuple[str, str, datetime]]]:
    """memory.list's `applies="ended"`, resolved before the list reads: the namespace's
    session lineages that ended, and its merged branches as (repo tag, branch tag, merged
    at). Both empty when nothing ended or the reads failed (noted as partial)."""
    try:
        lines = await store.scoped_lines(org, namespace)
        sids: dict[str, set[str]] = {}
        for ln in lines:
            if ln.is_session:
                sids.setdefault(ln.lineage, set()).add(ln.sid)
        runs = await _lineage_runs(org, namespace, sids)
        now = naive_utc_now()
        ended = sorted(lin for lin, held in runs.items() if _ended_at(held, now) is not None)
        pairs = {
            (ln.repo_tag, ln.branch_tag)
            for ln in lines
            if not ln.is_session and ln.repo_tag and ln.branch_tag
        }
        merged = sorted((r, b, at) for (r, b), at in (await _merges(org, namespace, pairs)).items())
    except Exception as e:  # noqa: BLE001 — an unread end lists no row as ended
        degradations.partial("memory.list", "fact_scope_unverified", e)
        return [], []
    return ended, merged


async def scoped_ended(org: str, namespace: str, since: datetime) -> ScopedEnded:
    """How many of the caller's session and branch rows of the request's repository ended
    between `since` and now, newest first, with the keys of the first few. Zero with no
    caller to name."""
    actors = sorted({a for a in (session_owner(), writer_actor()) if a})
    if not actors:
        return ScopedEnded()
    rows = await store.own_scoped_rows(org, namespace, actors, current_request_repo())
    now = naive_utc_now()
    lineages: dict[str, set[str]] = {}
    pairs: set[tuple[str, str]] = set()
    for r in rows:
        if fact_scope.fact_scope_of(r.tags) == "session":
            lineages.setdefault(r.lineage, set()).add(r.sid)
        else:
            pairs.add(_branch_pair(r.tags))
    runs = await _lineage_runs(org, namespace, lineages)
    ends = {lin: _ended_at(held, now) for lin, held in runs.items()}
    merges = await _merges(org, namespace, pairs)
    ended = []
    for r in rows:
        if fact_scope.fact_scope_of(r.tags) == "session":
            at = ends[r.lineage]
            done = at is not None and since <= at
        else:
            at = merges.get(_branch_pair(r.tags))
            done = at is not None and since <= at and r.created_at <= at
        if done:
            ended.append(r.memory_key)
    return ScopedEnded(count=len(ended), keys=ended[:_KEYS_SHOWN])


def _branch_pair(tags: Sequence[str]) -> tuple[str, str]:
    """(repo tag, branch tag) of a branch row."""
    _, repo, branch = fact_scope.scope_key(tags, "")
    return fact_scope.REPO_PREFIX + repo, fact_scope.BRANCH_PREFIX + branch
