"""The intents of the runs `run.active` lists when asked `with_intents`: each run's count
and sample of files in its own repository, and its overlaps with the other live runs of
the listed runs' repositories.

A live run is an active one of a namespace the call reads, or, while presence is not off,
one of another namespace with presence on and activity in the last hour that the caller
is shown at some tier (`_presence_arm`). Only the keys a listed run and another live run
hold are read (`run_intents.contested`), never every intent row, and only from the oldest
live run's start on, so a board that polls reads what changes; a row only a read of the
code index writes counts only in a repository whose code index the caller reads. So
every key the read's limit counts is held by a listed run and a run the caller is shown.
Each overlap is classified as `run.intent` classifies one (`shared_pairs`), with the
listed run as the caller, and projected to the other run's tier: a run the viewer does
not read is shown as presence, as a hidden overlap naming only the listed run's own file
or symbol, or not at all. No overlap carries the other run's declared summary: the board
reads none.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core.ch import get_client
from server.core.datetimes import to_naive_utc
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape
from server.tasks.app import run_visibility
from server.tasks.domain.intents import IntentHit, from_code_index, shared_pairs
from server.tasks.domain.run_visibility import PresenceScope, Tier
from server.tasks.store import run_intents as intent_store
from server.tasks.store import run_state as state_store
from server.tasks.store.rows import RunStateRow

type Pair = tuple[str, str]

# A time no row holds, for a run with no start or activity read.
_EPOCH = datetime(1970, 1, 1)
# The namespaces of live runs with presence on that one page of the board's read of them
# returns: the board checks each page before it reads the next.
PRESENCE_NAMESPACES: Final = 512  # not a setting: a page of one request's reach checks


class BoardRun(NamedTuple):
    """A listed run as the board reads it: its live-state row, its tier and the start
    its run row holds, which stands in for a live-state row that holds none."""

    state: RunStateRow
    tier: Tier
    started_at: datetime | None


class _Entry(NamedTuple):
    """A live run's row on a contested key, whichever statement read it."""

    repo_id: str
    path: str
    symbol: str
    namespace: str
    run_id: str
    kind: str

    @property
    def run(self) -> Pair:
        return self.namespace, self.run_id


async def board_intents(
    org: str,
    listed: Mapping[Pair, BoardRun],
    *,
    namespaces: Sequence[str],
    own: Collection[str],
    scope: PresenceScope,
) -> tuple[dict[Pair, dict[str, Any]], bool]:
    """Each listed run's `intents` (`paths`, `sample`, `overlaps`), by `(namespace,
    run_id)`, and whether a read was cut. A run of `own`'s principals is the caller's,
    and every other run is tiered under `scope`. With no active listed run no overlap is
    read. A request that reads intents is priced as shape `intents`, whatever presence
    it read."""
    out: dict[Pair, dict[str, Any]] = {
        p: {"paths": 0, "sample": [], "overlaps": []} for p in listed
    }
    # The listed runs that name a repository: the files of each are counted in it, and
    # the overlaps are read in theirs.
    named = [run for run in listed.values() if run.state.get("repo_id")]
    if not named:
        return out, False
    note_budget_shape("intents")
    ch = get_client()
    runs = [
        (str(run.state["namespace"]), str(run.state["run_id"]), str(run.state["repo_id"]))
        for run in named
    ]
    # Every intent row of a run was written after it began.
    since = min(_started(run) for run in named)
    counting = intent_store.path_counts(ch, org, runs, since=since)
    paths: list[dict[str, Any]] = []
    symbols: list[dict[str, Any]] = []
    causes: list[str] = []
    if any(r.state.get("status") == "active" for r in named):
        repo_ids = sorted({repo_id for _, _, repo_id in runs})
        counts, (paths, symbols, causes) = await asyncio.gather(
            counting, _contested(ch, org, sorted(listed), repo_ids, namespaces, scope)
        )
    else:
        counts = await counting
    for c in counts:
        out[(str(c["namespace"]), str(c["run_id"]))] |= {
            "paths": int(c["n"]),
            "sample": sorted(str(p) for p in c["sample"]),
        }
    for cause in causes:
        degradations.partial("run_active", cause)
    entries = _entries(paths, symbols)
    for pair, overlaps in (await _overlaps(org, listed, entries, own, scope)).items():
        out[pair]["overlaps"] = overlaps
    return out, bool(causes)


async def _contested(
    ch: Any,
    org: str,
    listed: Sequence[Pair],
    repo_ids: Sequence[str],
    namespaces: Sequence[str],
    scope: PresenceScope,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """The keys of `repo_ids` a run of `listed` and another live run hold
    (`run_intents.contested`), read over the live runs the caller is shown, with the rows
    only a read of the code index writes counted in the repositories whose code index it
    reads (`audiences`, as `_overlaps` asks)."""
    reach = await run_visibility.audiences(org, repo_ids)
    indexed = [rid for rid in repo_ids if reach[rid].audience != "none"]
    presence = (
        None if scope == "off" else await _presence_arm(ch, org, repo_ids, indexed, namespaces)
    )
    return await intent_store.contested(
        ch, org, repo_ids, namespaces, listed=listed, indexed=indexed, presence=presence
    )


async def _presence_arm(
    ch: Any, org: str, repo_ids: Sequence[str], indexed: Sequence[str], namespaces: Sequence[str]
) -> intent_store.PresenceArm:
    """The runs of other namespaces than `namespaces` that the live set holds: those
    `tiers` answers at a tier above NONE, so none the caller is not shown takes a place
    under the read's limit. In a repository of `indexed`, where the caller has an
    audience, any but those of the restricted namespaces it does not read
    (`namespaces_at_none`); in another, those of the namespaces it reads alone
    (`_read_among_live`). Where the restricted set cannot be read, `tiers` answers every
    namespace the caller does not read at NONE, so the arm holds, in every repository,
    the runs of those it reads alone, and `run_presence: restricted_unread` is noted."""
    unlisted = await run_visibility.namespaces_at_none(org)
    if unlisted is None:
        degradations.partial("run_presence", "restricted_unread")
        read = await _read_among_live(ch, org, repo_ids, exclude_nss=namespaces)
        return intent_store.PresenceArm(repo_ids=[], exclude_nss=[], read_nss=read)
    bare = [rid for rid in repo_ids if rid not in indexed]
    excluded = [*namespaces, *unlisted]
    read = await _read_among_live(ch, org, bare, exclude_nss=excluded) if bare else []
    return intent_store.PresenceArm(repo_ids=indexed, exclude_nss=unlisted, read_nss=read)


async def _read_among_live(
    ch: Any, org: str, repo_ids: Sequence[str], *, exclude_nss: Sequence[str]
) -> list[str]:
    """The namespaces the caller reads, with the verdicts `tiers` reads
    (`namespaces_read`), among those but `exclude_nss` of the live runs with presence on
    in `repo_ids` (`presence_namespaces`), read `PRESENCE_NAMESPACES` a page until the
    read is exhausted, each page checked before the next is read."""
    read: list[str] = []
    after = ""
    while True:
        page = await state_store.presence_namespaces(
            ch, org, repo_ids, exclude_nss=exclude_nss, after=after, limit=PRESENCE_NAMESPACES
        )
        read += await run_visibility.namespaces_read(org, page)
        if len(page) < PRESENCE_NAMESPACES:
            return read
        after = page[-1]


def _entries(
    paths: Iterable[Mapping[str, Any]], symbols: Iterable[Mapping[str, Any]]
) -> list[_Entry]:
    """Every live run's row on a contested key, from the hits of each statement: a
    contested file's hits hold `(namespace, run_id, kind, symbol)`, a contested symbol's
    `(namespace, run_id, kind, path)`."""
    out = [
        _Entry(str(r["repo_id"]), str(r["k"]), str(h[3]), str(h[0]), str(h[1]), str(h[2]))
        for r in paths
        for h in r["hits"]
    ]
    out += [
        _Entry(str(r["repo_id"]), str(h[3]), str(r["k"]), str(h[0]), str(h[1]), str(h[2]))
        for r in symbols
        for h in r["hits"]
    ]
    return out


async def _overlaps(
    org: str,
    listed: Mapping[Pair, BoardRun],
    entries: Sequence[_Entry],
    own: Collection[str],
    scope: PresenceScope,
) -> dict[Pair, list[dict[str, Any]]]:
    """Each listed run's overlaps the viewer sees, the closest first, at most `OVERLAPS`.
    The other runs' live state is read for the runs on the contested keys alone. A row
    only a read of the code index writes counts only in a repository whose code index
    the viewer reads: any such overlap would show that the repository is indexed."""
    if not entries:
        return {}
    others = sorted({e.run for e in entries} - listed.keys())
    found, reach = await asyncio.gather(
        state_store.states_of(get_client(), org, others),
        run_visibility.audiences(org, {e.repo_id for e in entries}),
    )
    states: dict[Pair, Mapping[str, Any]] = {p: run.state for p, run in listed.items()}
    states |= {(str(s["namespace"]), str(s["run_id"])): s for s in found}
    hits = [
        IntentHit(e.repo_id, e.path, e.symbol, e.namespace, e.run_id, e.kind, _seen(states[e.run]))
        for e in entries
        if e.run in states
        and (reach[e.repo_id].audience != "none" or not from_code_index(e.kind, e.path))
    ]
    pairs = shared_pairs(hits, listed)
    if not pairs:
        return {}
    tiers = {p: run.tier for p, run in listed.items()}
    tiers |= await run_visibility.tiers(
        org,
        (
            run_visibility.tier_input(states[p])
            for p in {q.other for v in pairs.values() for q in v} - tiers.keys()
        ),
        scope=scope,
    )
    return {
        pair: run_visibility.seen_overlaps(found_pairs, states, tiers, own=own)
        for pair, found_pairs in pairs.items()
    }


def _started(run: BoardRun) -> datetime:
    """When a run began: its live state's start, else its run row's; the epoch for a run
    with neither."""
    return to_naive_utc(run.state.get("started_at")) or run.started_at or _EPOCH


def _seen(state: Mapping[str, Any]) -> datetime:
    """When a run last reported anything: the recency an overlap with it is ranked by."""
    return to_naive_utc(state.get("last_activity_at")) or _EPOCH
