"""The runs of a coding session, for the reads of one session and of the list of them.
Nothing here checks a role: the caller passes the namespaces it checked."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from server.core.ch import get_client
from server.core.datetimes import as_aware_utc
from server.tasks.app import repo_ref
from server.tasks.app.run import _parse_metadata
from server.tasks.domain.repo_ref import run_repo_name
from server.tasks.domain.run_states import BRANCH_CHARS
from server.tasks.domain.run_text import clean
from server.tasks.domain.session_runs import RunNamespace, SessionRun
from server.tasks.store import run_state as state_store
from server.tasks.store import runs as runs_store
from server.tasks.store.rows import RunStateRow


@dataclass(frozen=True, slots=True)
class RecentSession:
    """A session as its latest run describes it."""

    session_id: str
    client: str
    actor: str
    repo: str
    branch: str
    first_ts: datetime
    last_ts: datetime


# The runs `runs_of_session` lists, and the namespaces one page of
# `run_namespaces_of_session` lists; one past either says more follow.
SESSION_RUNS = runs_store.SESSION_RUNS
SESSION_NAMESPACES = runs_store.SESSION_NAMESPACES


async def run_namespaces_of_session(
    org: str, session_id: str, *, after: str = "", among: Sequence[str] | None = None
) -> list[RunNamespace]:
    """A page of the namespaces the runs begun in the session lie in, in any namespace of
    the org or of `among` where it is given, those after `after` in name order: at most
    SESSION_NAMESPACES + 1, one past the bound saying the next page starts after the
    last, each with the earliest start of its runs."""
    rows = await runs_store.session_run_namespaces(
        get_client(), org, session_id, after=after, among=among
    )
    return [RunNamespace(str(r["namespace"]), as_aware_utc(r["began"])) for r in rows]


async def runs_of_session(
    org: str, session_id: str, namespaces: Sequence[str]
) -> tuple[list[tuple[str, str]], list[SessionRun]]:
    """The runs begun in the session in `namespaces`, in `(namespace, run_id)` order: the
    pairs it lists, at most SESSION_RUNS + 1, one past the bound saying more follow, and
    the runs among them that name the session now."""
    ch = get_client()
    rows = await runs_store.session_runs(ch, org, session_id, namespaces)
    listed = [(str(r["namespace"]), str(r["run_id"])) for r in rows]
    kept = await runs_store.still_in_session(ch, org, session_id, listed)
    runs = [
        SessionRun(
            namespace=r["namespace"],
            run_id=r["run_id"],
            started_at=as_aware_utc(r["started_at"]),
            completed_at=as_aware_utc(r["completed_at"]),
            metadata=_parse_metadata(r["metadata"]),
        )
        for r in rows
        if (r["namespace"], r["run_id"]) in kept
    ]
    return listed, runs


async def states_of_runs(org: str, runs: Sequence[SessionRun]) -> list[RunStateRow]:
    """The live state of the runs that have one."""
    pairs = [(run.namespace, run.run_id) for run in runs]
    return await state_store.states_of(get_client(), org, pairs)


async def own_run_namespaces(org: str, actors: Sequence[str]) -> list[str]:
    """The namespaces the person of `actors` ran a session in lately."""
    return await state_store.own_namespaces(get_client(), org, actors) if actors else []


# The namespaces one page of `repo_run_namespaces` lists; one past it says there are more.
REPO_NAMESPACES = state_store.REPO_NAMESPACES


async def repo_run_namespaces(
    org: str,
    repo_ids: Sequence[str],
    own_actors: Sequence[str],
    *,
    after: tuple[int, str] | None = None,
    among: Sequence[str] | None = None,
) -> list[tuple[int, str]]:
    """A page of the namespaces sessions in `repo_ids` ran in lately, those of `own_actors`
    first, in any namespace of the org or of `among` where it is given, past `after`, as
    keys: 1 where one of those sessions was of `own_actors`, else 0, and the namespace. At
    most REPO_NAMESPACES + 1, one past the bound saying the next page starts after the
    last."""
    return await state_store.repo_namespaces(
        get_client(), org, repo_ids, own_actors, after=after, among=among
    )


async def recent_sessions(
    org: str,
    namespaces: Sequence[str],
    *,
    admin: Sequence[str],
    own_actors: Sequence[str],
    since: datetime,
    repo: str = "",
    repo_ids: Sequence[str] = (),
    branch: str = "",
    clients: Sequence[str] = (),
    before: tuple[datetime, str] | None = None,
    after: tuple[datetime, str] | None = None,
    limit: int,
) -> list[RecentSession]:
    """The sessions with a run in `namespaces`, latest activity first: everyone's in
    `admin`, those of `own_actors` elsewhere, between `after` and `before` by (last
    activity, session). `repo` is any reference `run.begin` takes; one that names no
    repository matches none, as a `branch` that names none does. `repo_ids` names
    repositories by their ids instead."""
    # Cleaned as a run's report stores it, so the two compare.
    named = clean(branch, BRANCH_CHARS)
    if branch and not named:
        return []
    ref = await repo_ref.resolve(org, repo)
    if repo and not (ref.repo_id or ref.name):
        return []
    rows = await state_store.recent_sessions(
        get_client(),
        org,
        namespaces,
        admin=admin,
        own_actors=own_actors,
        since=since,
        repo_ids=[ref.repo_id] if ref.repo_id else repo_ids,
        repo_name="" if ref.repo_id else ref.name,
        branch=named,
        clients=clients,
        before=before,
        after=after,
        limit=limit,
    )
    return [
        RecentSession(
            session_id=str(r["sid"]),
            client=str(r["client_v"]),
            actor=str(r["actor_v"]),
            repo=run_repo_name(r["repo_v"]),
            branch=str(r["branch_v"]),
            first_ts=as_aware_utc(r["first_at"]),
            last_ts=as_aware_utc(r["last_at"]),
        )
        for r in rows
    ]
