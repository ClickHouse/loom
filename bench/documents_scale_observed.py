"""The observed and recheck arms of the cutover load test (`documents_scale_load --arms`).

`observed` runs one observed `notion` source at the presenter cap
(`knowledge_observed_presenters_max`) over `--observed-items` items, every presenter's
listing served by the bench upstream (`bench/notion_upstream.py`), under the load mix at the
design rate. Over four cadences it measures:

- pass duration: from the first listing request of the first pass after setup (T0) until
  no presenting person's last complete listing is older than T0, judged against the cadence;
- latest listing only: after the second pass, each of `LATEST_SAMPLE` presenters' stored
  listing holds exactly what the upstream lists to them, and nothing of an earlier listing;
- distinct access sets: the presenter set ids of the mirror's live copies, against the sets
  the workload's presenting people make, read at once after the second pass;
- list rewrites: the rows the listing worker writes into `loom.documents`, `loom.chunks`
  and `loom.chunk_ivf` over the pass after `CHANGED` presenters' listings change, against
  the items whose presenter set changed;
- mirror reads: the permission-filtered p95 of the reading presenters' searches, and no hit
  outside the searching presenter's listing;
- presenting to readable: the time from each late presenter's present to the first search
  of theirs that returns an item of their listing, its p95 judged.

`recheck` sends paired `search.query` calls with `recheck_permissions: 10` and with 0 and
judges what the recheck adds to the p95, over pairs whose items the upstream answers within
its own p95.

Both arms read one setup (`OBSERVED`), run once with the mix stopped: the presenters'
accounts and grants, the source, every presenter's connection and presenter row, the
readers' presents and the first ingest. Everything is written in the bench org and kept for
the next run; `--observed-reuse` skips what a matching earlier run left, and
`--observed-teardown` removes the source and the presenters' grants after the arms.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import heapq
import itertools
import math
import random
import time
import uuid
from array import array
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from typing import Any, Final

import httpx

from bench import documents_scale as ds
from bench.documents_scale_arms import (
    Arm,
    ArmResult,
    ArmRun,
    Paired,
    People,
    PeopleRefused,
    Sent,
    Shared,
    bench_people,
    client,
    paired_delta,
    probe_built,
    withheld_row,
)
from bench.notion_upstream import HOST, MARKER, NotionUpstream, item_of
from bench.scale_load import (
    LOGGED_SINCE,
    LOGGED_UNTIL,
    _pct,
    call_outcome,
    flush_logs,
    open_loop_at,
)

INTEGRATION_TOKEN: Final = "bench-integration-token"  # the source's credential: one printable word
SAMPLED: Final = 100  # presenters who sign in and keep sessions: half read, half present late
CHANGED: Final = 100  # presenters whose listings change between two passes
CHANGE_ITEMS: Final = 50  # items each of them loses from their team's set, and gains from another
LISTING_SAMPLE_MAX: Final = 10_000  # a late presenter's listing: up to this many items
PRESENTING_READABLE_P95_S: Final = 3_600
MIRROR_P95_MS: Final = 2_000  # the permission-filtered search p95
RECHECK_ITEMS: Final = 10  # hits a recheck reads again
RECHECK_ADDED_P95_MS: Final = 1_000
PAIRS: Final = 500
PAIR_RATE: Final = 1.0  # calls a second of the paired stream, both sides together
LOOKUP_MS: Final = (40,) * 94 + (400,) * 6  # the upstream's page-read times, drawn per item
UPSTREAM_P95_MS: Final = round(_pct(list(LOOKUP_MS), 0.95))

TEAM_SIZE: Final = 50
SHARED_SHARE: Final = 0.2  # items every presenter lists: spaces meant for everyone
ZIPF_S: Final = 1.1  # the skew of the items' sets
ITEMS: Final = 1_000_000
CADENCE_S: Final = 3_600
OBSERVED_CADENCES: Final = 4  # the wait for T0, the pass, the second pass, the changed pass
OBS_NS: Final = "obs"
SOURCE_NAME: Final = "obs-src"
ADMIN_EMAIL: Final = "obs-admin@example.com"
CREDENTIAL_PREFIX: Final = "bench-presenter-"
ITEM_LINES: Final = 3  # body lines of an item's text, after its title
LINE_WORDS: Final = 20

POLL_S: Final = 60.0  # presenter rows are read this often while a pass runs
READABLE_POLL_S: Final = 30.0
LATE_EVERY_S: Final = 10.0
ROUTE_S: Final = 300.0  # the listing worker's first request is waited for this past a cadence
LATEST_SAMPLE: Final = 200
LATEST_RETRY_S: Final = 60.0  # an earlier listing's rows are deleted asynchronously
PRESENTER_BATCH: Final = 10_000
FIRST_INGEST_MAX_S: Final = 86_400.0
CONNECT_CONCURRENCY: Final = 16
LISTING_WORKER: Final = "knowledge_source_sync"
REWRITE_TABLES: Final = ("loom.documents", "loom.chunks", "loom.chunk_ivf")
NAME: Final = "observed"  # the shared setup's name, and its key in `ArmRun.held`

Row = dict[str, Any]


# --- the workload -------------------------------------------------------------------------


def _from(values: Sequence[int], start: int) -> Iterator[int]:
    for i in range(start, len(values)):
        yield values[i]


@dataclass(frozen=True)
class ObservedWorkload:
    """Who lists what, deterministic per seed. Presenters fall into teams of `team_size`;
    the items fall into exactly `access_sets` presenter sets: one per team, the
    all-presenters set for the shared items, and distinct unions of two to four teams. Item
    `i` below the set count is in set `i`, so every set holds an item; any other is in the
    all-presenters set with probability `shared_share`, else in a set drawn by a Zipf draw
    (s = `ZIPF_S`). A listing names its items in ascending order, which is the upstream's
    latest-edit-first order. A late presenter lists only the first `LISTING_SAMPLE_MAX`
    items of theirs. `changes`, a seed, changes `CHANGED` presenters' listings
    (`with_changes`); 0 changes none."""

    presenters: int
    items: int
    access_sets: int
    team_size: int = TEAM_SIZE
    shared_share: float = SHARED_SHARE
    seed: int = 1
    changes: int = 0

    def __post_init__(self) -> None:
        teams = self.teams
        if self.presenters < SAMPLED or teams < 2:
            raise ValueError(
                f"{self.presenters} presenters in teams of {self.team_size}: the arms need "
                f"{SAMPLED} sampled presenters in at least two teams"
            )
        unions = sum(math.comb(teams, k) for k in range(2, min(4, teams) + 1))
        most = teams + 1 + unions - (1 if teams <= 4 else 0)
        if not teams + 1 <= self.access_sets <= most:
            raise ValueError(
                f"{self.access_sets} access sets: {teams} teams make {teams + 1} to {most}"
            )
        if self.items < self.access_sets:
            raise ValueError(f"{self.items} items cannot fill {self.access_sets} access sets")

    @property
    def teams(self) -> int:
        return -(-self.presenters // self.team_size)

    def team(self, presenter: int) -> int:
        return presenter // self.team_size

    def members(self, team: int) -> range:
        return range(team * self.team_size, min((team + 1) * self.team_size, self.presenters))

    @cached_property
    def _sets(self) -> tuple[frozenset[int], ...]:
        """Each set's teams: the teams' own, then all of them, then the unions."""
        teams = self.teams
        sets = [frozenset({t}) for t in range(teams)]
        sets.append(frozenset(range(teams)))
        seen = set(sets)
        rng = random.Random(f"{self.seed}:sets")
        while len(sets) < self.access_sets:
            drawn = frozenset(rng.sample(range(teams), rng.randint(2, min(4, teams))))
            if drawn not in seen:
                seen.add(drawn)
                sets.append(drawn)
        return tuple(sets)

    @cached_property
    def _item_set(self) -> array[int]:
        """The set index of each item."""
        n_sets = len(self._sets)
        shared = self.teams  # the all-presenters set
        others = [s for s in range(n_sets) if s != shared]
        rng = random.Random(f"{self.seed}:items")
        rng.shuffle(others)
        weights = list(itertools.accumulate(1 / rank**ZIPF_S for rank in range(1, len(others) + 1)))
        rest = self.items - n_sets
        drawn = rng.choices(others, cum_weights=weights, k=rest)
        flags = [rng.random() < self.shared_share for _ in range(rest)]
        out = array("I", range(n_sets))
        out.extend(shared if f else s for f, s in zip(flags, drawn, strict=True))
        return out

    @cached_property
    def _by_set(self) -> tuple[array[int], ...]:
        """Each set's items, ascending."""
        out = tuple(array("I") for _ in self._sets)
        for item, s in enumerate(self._item_set):
            out[s].append(item)
        return out

    @cached_property
    def _team_sets(self) -> tuple[tuple[int, ...], ...]:
        """The sets that hold each team."""
        return tuple(
            tuple(s for s, teams in enumerate(self._sets) if t in teams) for t in range(self.teams)
        )

    @cached_property
    def _sampled(self) -> tuple[tuple[int, ...], tuple[int, ...]]:
        rng = random.Random(f"{self.seed}:sampled")
        picks: list[int] = []
        used: set[int] = set()
        for k in range(SAMPLED):
            free = [p for p in self.members(k % self.teams) if p not in used]
            if not free:
                raise ValueError(f"team {k % self.teams} has no presenter left to sample")
            p = rng.choice(free)
            used.add(p)
            picks.append(p)
        return tuple(picks[0::2]), tuple(picks[1::2])

    def sampled(self) -> tuple[Sequence[int], Sequence[int]]:
        """(readers, late): `SAMPLED // 2` each, the k-th pick in team k mod the teams."""
        return self._sampled

    @cached_property
    def _late_cut(self) -> dict[int, int]:
        """Each late presenter whose listing passes `LISTING_SAMPLE_MAX` -> its last item."""
        cuts = {}
        for p in self._sampled[1]:
            first = self._page(p, -1, LISTING_SAMPLE_MAX + 1, cut=False)
            if len(first) > LISTING_SAMPLE_MAX:
                cuts[p] = first[LISTING_SAMPLE_MAX - 1]
        return cuts

    @cached_property
    def _changes(self) -> dict[int, tuple[frozenset[int], tuple[int, ...]]]:
        """Each changed presenter -> (the items they lost, those they gained, ascending)."""
        if not self.changes:
            return {}
        rng = random.Random(f"{self.seed}:changes:{self.changes}")
        sampled = {*self._sampled[0], *self._sampled[1]}
        big = [t for t in range(self.teams) if len(self._by_set[t]) >= CHANGE_ITEMS]
        chosen = [p for p in range(self.presenters) if p not in sampled and self.team(p) in big]
        if len(big) < 2 or len(chosen) < CHANGED:
            raise ValueError(
                f"{CHANGED} unsampled presenters in teams of {CHANGE_ITEMS} items or more, "
                "in two teams at least, are needed to change"
            )
        out = {}
        for p in sorted(rng.sample(chosen, CHANGED)):
            t = self.team(p)
            lost = frozenset(rng.sample(self._by_set[t], CHANGE_ITEMS))
            other = rng.choice([u for u in big if u != t])
            out[p] = (lost, tuple(sorted(rng.sample(self._by_set[other], CHANGE_ITEMS))))
        return out

    def latest_sample(self) -> tuple[int, ...]:
        """The presenters whose stored listings the latest-listing check reads: drawn by
        the seed among every presenter but the late."""
        late = set(self._sampled[1])
        among = [p for p in range(self.presenters) if p not in late]
        return tuple(
            random.Random(f"{self.seed}:latest").sample(among, min(LATEST_SAMPLE, len(among)))
        )

    def with_changes(self, seed: int) -> ObservedWorkload:
        """The workload with `CHANGED` unsampled presenters' listings changed by `seed`:
        each loses `CHANGE_ITEMS` items of their team's set and gains as many of another
        team's. What does not depend on the changes is shared with this one."""
        changed = replace(self, changes=seed)
        for name in ("_sets", "_item_set", "_by_set", "_team_sets", "_sampled", "_late_cut"):
            if name in self.__dict__:
                changed.__dict__[name] = self.__dict__[name]
        return changed

    @property
    def touched(self) -> tuple[int, ...]:
        """The presenters `with_changes` changed."""
        return tuple(self._changes)

    @cached_property
    def items_changed(self) -> frozenset[int]:
        """The items whose presenter set the changes changed."""
        return frozenset(i for lost, gained in self._changes.values() for i in (*lost, *gained))

    @property
    def changed_items(self) -> int:
        return len(self.items_changed)

    def _page(self, presenter: int, after: int, n: int, *, cut: bool = True) -> list[int]:
        lost, gained = self._changes.get(presenter, (frozenset(), ()))
        last = self._late_cut.get(presenter) if cut else None
        streams = [
            _from(self._by_set[s], _after(self._by_set[s], after))
            for s in self._team_sets[self.team(presenter)]
        ]
        streams.append(_from(gained, _after(gained, after)))
        out: list[int] = []
        for item in heapq.merge(*streams):
            if last is not None and item > last:
                break
            if item not in lost:
                out.append(item)
                if len(out) == n:
                    break
        return out

    def listing_page(self, presenter: int | None, after: int, n: int) -> list[int]:
        """Up to `n` items past `after` that `presenter` lists, ascending; None for the
        source's own credential, which lists every item."""
        if presenter is None:
            return list(range(after + 1, min(after + 1 + n, self.items)))
        return self._page(presenter, after, n)

    def listing(self, presenter: int) -> Sequence[int]:
        """The items `presenter` lists, ascending."""
        return self._page(presenter, -1, self.items)

    def lists(self, presenter: int, item: int) -> bool:
        lost, gained = self._changes.get(presenter, (frozenset(), ()))
        if item in lost:
            return False
        if item in gained:
            return True
        last = self._late_cut.get(presenter)
        if last is not None and item > last:
            return False
        return self.team(presenter) in self._sets[self._item_set[item]]

    def set_of(self, item: int) -> frozenset[int]:
        """The presenters who list `item`."""
        teams = self._sets[self._item_set[item]]
        listers = {p for t in teams for p in self.members(t) if self.lists(p, item)}
        listers.update(p for p, (_lost, gained) in self._changes.items() if item in gained)
        return frozenset(listers)

    def stored_sets(self, presenting: AbstractSet[int]) -> int:
        """The distinct presenter sets the items make, counting only `presenting`, of two
        presenters or more: an item only one presenter lists is held back unstored."""
        presenting = frozenset(presenting)
        cut_teams = {self.team(p) for p in self._late_cut if p in presenting}
        found: set[frozenset[int]] = set()
        for s, teams in enumerate(self._sets):
            items = self._by_set[s]
            plain = frozenset(p for t in teams for p in self.members(t) if p in presenting)
            special = [i for i in items if i in self.items_changed] if self._changes else []
            if teams & cut_teams:
                special = list(items)
            elif len(special) < len(items):
                found.add(plain)
            found.update(frozenset(self.set_of(i) & presenting) for i in special)
        return sum(len(s) >= 2 for s in found)

    def latency_ms(self, item: int) -> int:
        """The upstream's page-read time for `item`, drawn from `LOOKUP_MS`."""
        h = hashlib.blake2b(f"{self.seed}:{item}".encode(), digest_size=8).digest()
        return LOOKUP_MS[int.from_bytes(h, "big") % len(LOOKUP_MS)]

    def email(self, presenter: int) -> str:
        return f"obs-{presenter}@example.com"

    def credential(self, presenter: int) -> str:
        """The upstream credential the bench upstream maps to `presenter`."""
        return f"{CREDENTIAL_PREFIX}{presenter}"

    def presenter_of(self, credential: str) -> int | None:
        rest = credential.removeprefix(CREDENTIAL_PREFIX)
        if rest == credential or not rest.isdecimal() or str(int(rest)) != rest:
            return None
        p = int(rest)
        return p if p < self.presenters else None


def _after(values: Sequence[int], after: int) -> int:
    """The index of the first of the ascending `values` above `after`."""
    lo, hi = 0, len(values)
    while lo < hi:
        mid = (lo + hi) // 2
        if values[mid] <= after:
            lo = mid + 1
        else:
            hi = mid
    return lo


def item_text(seed: int, item: int) -> str:
    """Item `item`'s text: a title line naming the item, then `ITEM_LINES` lines of corpus
    words drawn with the corpus's skew."""
    rng = random.Random(f"{seed}:text:{item}")
    title = f"{ds.query_text(rng, 4)} obs{item:07d}"
    return "\n".join([title, *(ds.query_text(rng, LINE_WORDS) for _ in range(ITEM_LINES))])


def item_query(seed: int, item: int) -> str:
    """The search that should find `item`: its title."""
    return item_text(seed, item).split("\n", 1)[0]


# --- what the arms read -------------------------------------------------------------------


@dataclass
class Held:
    """The shared setup's state, kept in `run.held[NAME]`."""

    workload: ObservedWorkload
    upstream: NotionUpstream
    cannot: str = ""  # why the upstream cannot serve, or the setup failed
    set_up: bool = False
    people: People | None = None
    admin: People | None = None
    source_id: str = ""
    notice_version: int = 0
    mirror: str = ""
    cadence_s: int = 0
    first_ingest_s: float | None = None
    reused: bool = False
    seen: dict[str, int] = field(default_factory=Counter)  # requests sent, by step

    @property
    def readers(self) -> Sequence[int]:
        return self.workload.sampled()[0]

    @property
    def late(self) -> Sequence[int]:
        return self.workload.sampled()[1]

    async def headers(self, presenter: int, arm: str, step: str) -> dict[str, str]:
        """A sampled presenter's session and the request's id."""
        if self.people is None:
            raise PeopleRefused("the presenters have no sessions")
        session = await self.people.headers(self.workload.email(presenter))
        return {**session, **request_headers(self, arm, step)}


def held_of(run: ArmRun) -> Held:
    held = run.held.get(NAME)
    if not isinstance(held, Held):
        raise PeopleRefused("the observed setup did not run")
    return held


def request_headers(held: Held, arm: str, step: str) -> dict[str, str]:
    """The `X-Request-Id` of a request the arm sends, numbered within its step."""
    key = f"{arm}-{step}"
    held.seen[key] += 1
    return {"X-Request-Id": f"obs-{key}-{held.seen[key]}"}


def comment(arm: str, step: str) -> dict[str, str]:
    """The settings of a direct statement, so its reads are found in the query log."""
    return {"log_comment": f"observed:{arm}:{step}"}


def rows_of(ch: Any, sql: str, params: Mapping[str, Any], arm: str, step: str) -> list[Row]:
    result = ch.query(sql, parameters=dict(params), settings=comment(arm, step))
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


def listing_rows(ch: Any, params: Mapping[str, Any]) -> list[tuple[str, str]]:
    """A presenter's stored listing rows (pass id, address), as tuples: a listing holds up
    to every item."""
    found = ch.query(LISTING_SQL, parameters=dict(params), settings=comment(NAME, "latest"))
    return [(str(r[0]), str(r[1])) for r in found.result_rows]


async def read(ch: Any, sql: str, params: Mapping[str, Any], arm: str, step: str) -> list[Row]:
    return await asyncio.to_thread(rows_of, ch, sql, params, arm, step)


async def setting_of(run: ArmRun, name: str) -> Any:
    """The deployment's value of the setting `name`, as `settings.list` answers it."""
    async with client(run, run.admin) as http:
        r = await http.post("/v1/admin/settings.list", json={"prefix": name})
    r.raise_for_status()
    found = [s for s in r.json().get("settings") or [] if s.get("name") == name]
    if not found:
        raise LookupError(f"settings.list does not name {name}")
    return found[0].get("value")


def obs_search(run: ArmRun, query: str, **extra: Any) -> dict[str, Any]:
    return {
        "org": run.org,
        "namespace": OBS_NS,
        "query": query,
        "top_k": ds.TOP_K,
        "namespace_scope": "this",
        **extra,
    }


@functools.cache
def _result_paths() -> tuple[str, ...]:
    from server.memory.api.ops_loom_search import search as search_op

    return tuple(search_op.reply_shape.paths)  # type: ignore[union-attr]


def hit_items(answer: Mapping[str, Any]) -> list[int]:
    """The items a search answer's hits name, in rank order; a hit of no item is left out."""
    out: list[int] = []
    for path in _result_paths():
        section, key = path.split(".")
        for h in (answer.get(section) or {}).get(key) or []:
            item = item_of(str(h.get("source_uri") or ""))
            if item is not None and item not in out:
                out.append(item)
    return out


def leaked(w: ObservedWorkload, presenter: int, answer: Mapping[str, Any]) -> int:
    """The hits of a presenter's search whose item their listing lacks."""
    return sum(not w.lists(presenter, item) for item in hit_items(answer))


def _answer(r: httpx.Response | None) -> dict[str, Any]:
    if r is None:
        return {}
    try:
        got = r.json()
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def refusal(r: httpx.Response) -> str:
    """A refused call's code and text."""
    detail = _answer(r).get("detail")
    message = detail.get("message") if isinstance(detail, dict) else detail
    return f"{call_outcome(r)}: {str(message or r.text)[:300]}"


# --- statements ---------------------------------------------------------------------------

PRESENTERS_SQL: Final = (
    "SELECT person, state, complete_pass, first_listing_state, "
    "toUnixTimestamp64Milli(last_complete_listing_at) AS listed_ms, listing_requests "
    "FROM loom.knowledge_source_presenters FINAL "
    "WHERE org = {org:String} AND source_id = {id:String}"
)
LISTING_SQL: Final = (
    "SELECT pass_id, address FROM loom.knowledge_presenter_listing "
    "WHERE org = {org:String} AND source_id = {id:String} AND presenter = {person:String}"
)
# The distinct presenter set ids of the mirror's live copies: the live filter of the
# document tally under ClickHouse, the live heads under Postgres, where `access_json`
# defaults to '' and '' is no JSON.
ACCESS_SETS_CH: Final = (
    "SELECT uniqExact(JSONExtractString(access_json, 'presenters')) AS n "
    "FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {mirror:String} "
    "AND superseded_at IS NULL AND JSONExtractString(access_json, 'presenters') != ''"
)
ACCESS_SETS_PG: Final = (
    "SELECT count(DISTINCT NULLIF(row->>'access_json', '')::jsonb->>'presenters') AS n "
    "FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2 AND NOT deleted "
    "AND NULLIF(row->>'access_json', '')::jsonb->>'presenters' <> ''"
)
UNSTAMPED_SQL: Final = (
    "SELECT countIf(set_id = 0) AS unstamped, count() AS rows FROM loom.chunk_ivf "
    "WHERE org = {org:String} AND namespace = {mirror:String}"
)
LIVE_ITEMS_SQL: Final = (
    "SELECT count() AS n FROM loom.documents FINAL WHERE org = {org:String} "
    "AND namespace = {mirror:String} AND superseded_at IS NULL"
)
TURNS_SQL: Final = (
    "SELECT request_id AS turn, sum(upstream_cost_usd) AS usd FROM loom.agent_events "
    "WHERE org = {org:String} AND operation = {op:String} AND args['source_id'] = {id:String} "
    "AND ts >= fromUnixTimestamp64Milli({s:Int64}) AND ts <= fromUnixTimestamp64Milli({u:Int64}) "
    "GROUP BY turn"
)
CLUSTER_SQL_DB: Final = "loom"


def rewrites_sql(cluster: str) -> str:
    """The rows each tagged insert of the listing worker wrote into the copy tables, from
    every replica's query log when `cluster` names their cluster."""
    log = f"clusterAllReplicas('{cluster}', system.query_log)" if cluster else "system.query_log"
    return (
        "SELECT log_comment AS tag, t AS tbl, sum(written_rows) AS written "
        f"FROM {log} ARRAY JOIN tables AS t "
        f"WHERE {LOGGED_SINCE} AND {LOGGED_UNTIL} AND type = 'QueryFinish' "
        "AND query_kind = 'Insert' AND t IN {tables:Array(String)} "
        f"AND startsWith(log_comment, 'worker.{LISTING_WORKER}') GROUP BY tag, tbl"
    )


def log_cluster(ch: Any, env: Mapping[str, str]) -> str:
    """The cluster whose replicas the query-log reads ask, as the server finds it: the
    database's own name when it is Replicated, else `LOOM_CH_CLUSTER` when it lists more
    than one server; '' for the connected server alone."""
    from server.core.replicas import CLUSTER_SQL

    name = env.get("LOOM_CH_CLUSTER") or "default"
    found = ch.query(
        CLUSTER_SQL,
        parameters={"db": CLUSTER_SQL_DB, "c": name},
        settings=comment("observed", "cluster"),
    ).result_rows
    replicated, servers = found[0] if found else (False, 0)
    if replicated:
        return CLUSTER_SQL_DB
    return name if int(servers) > 1 else ""


# --- judging ------------------------------------------------------------------------------


def pending(rows: Iterable[Mapping[str, Any]], before_ms: int) -> int:
    """Presenting people (neither waiting nor stopped) whose last complete listing is
    older than `before_ms`."""
    return sum(r["state"] == "presenting" and int(r["listed_ms"]) < before_ms for r in rows)


def passed(snapshot: Mapping[str, str], rows: Iterable[Mapping[str, Any]]) -> bool:
    """Whether every person of `snapshot` (person -> their listing's pass then) who still
    presents has completed a listing since."""
    now = {str(r["person"]): r for r in rows}
    return all(
        now[p]["state"] != "presenting" or str(now[p]["complete_pass"]) != was
        for p, was in snapshot.items()
        if p in now
    )


def complete_passes(
    rows: Iterable[Mapping[str, Any]], leave_out: AbstractSet[str]
) -> dict[str, str]:
    return {
        str(r["person"]): str(r["complete_pass"])
        for r in rows
        if r["state"] == "presenting" and str(r["person"]) not in leave_out
    }


def pass_seconds(samples: Sequence[tuple[float, int]], t0: float) -> float | None:
    """The seconds from `t0` to the first sample (time, pending) with none pending."""
    return next((round(t - t0, 1) for t, n in samples if n == 0), None)


def tagged(comment_text: str, tags: AbstractSet[str]) -> bool:
    """Whether a statement's `log_comment` is one of `tags`, a digest after it or not."""
    return any(comment_text == t or comment_text.startswith(t + " ") for t in tags)


def rewrites(rows: Iterable[Mapping[str, Any]], tags: AbstractSet[str]) -> dict[str, int]:
    """The rows written into each copy table by the statements `tags` names."""
    out = dict.fromkeys(REWRITE_TABLES, 0)
    for r in rows:
        table = str(r["tbl"])
        if table in out and tagged(str(r["tag"]), tags):
            out[table] += int(r["written"])
    return out


def latest_only(
    stored: Iterable[tuple[str, str]], current: str, expected: AbstractSet[int]
) -> tuple[int, int]:
    """(extra, missing): stored listing rows (pass id, address) of another pass than
    `current` or of an item not `expected`, and expected items the current pass lacks."""
    extra = 0
    have: set[int] = set()
    for pass_id, address in stored:
        item = item_of(str(address))
        if str(pass_id) != current or item not in expected:
            extra += 1
        else:
            have.add(item)
    return extra, len(expected - have)


def summary_s(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "max": None}
    return {
        "n": len(values),
        "p50": round(_pct(list(values), 0.5), 1),
        "p95": round(_pct(list(values), 0.95), 1),
        "max": round(max(values), 1),
    }


def readable_misses(times: Mapping[str, float | None]) -> tuple[dict[str, Any], list[str]]:
    """The readable times' summary and their misses: a p95 past
    `PRESENTING_READABLE_P95_S`, and each presenter whose item never came back."""
    done = [t for t in times.values() if t is not None]
    misses = [f"{who}: its item was never readable" for who, t in times.items() if t is None]
    figures = summary_s(done)
    if figures["p95"] is not None and figures["p95"] > PRESENTING_READABLE_P95_S:
        misses.insert(
            0, f"presenting to readable p95 {figures['p95']} s > {PRESENTING_READABLE_P95_S} s"
        )
    return figures, misses


@dataclass
class Reads:
    """The reading presenters' searches: their times, errors and leaks."""

    ms: list[float] = field(default_factory=list)
    errors: int = 0
    leaks: int = 0
    calls: int = 0

    def figures(self) -> dict[str, Any]:
        def q(x: float) -> float | None:
            return round(_pct(self.ms, x), 1) if self.ms else None

        return {
            "calls": self.calls,
            "errors": self.errors,
            "p50_ms": q(0.5),
            "p95_ms": q(0.95),
            "p99_ms": q(0.99),
            "leaks": self.leaks,
        }


# --- the shared setup ---------------------------------------------------------------------


def _presenters_wanted(args: argparse.Namespace) -> int:
    from server.settings import settings

    return int(args.observed_presenters or settings.knowledge_observed_presenters_max)


def workload_for(args: argparse.Namespace, presenters: int) -> ObservedWorkload:
    return ObservedWorkload(
        presenters,
        args.observed_items,
        args.observed_access_sets or presenters // 25,
        seed=args.seed,
    )


@contextmanager
def serve(run: ArmRun, args: argparse.Namespace) -> Iterator[str]:
    """The bench upstream on `--upstream-bind` for the block, serving the workload of the
    run's arguments: '' when it serves, else why not."""
    run.held.pop(NAME, None)
    try:
        workload = workload_for(args, _presenters_wanted(args))
    except ValueError as e:
        yield f"the observed workload cannot be built: {e}"
        return
    upstream = NotionUpstream(
        workload, functools.partial(item_text, workload.seed), integration_token=INTEGRATION_TOKEN
    )
    held = run.held[NAME] = Held(workload, upstream)
    with ExitStack() as stack:
        try:
            stack.enter_context(
                upstream.serving(args.upstream_bind, args.upstream_cert, args.upstream_key)
            )
        except OSError as e:
            held.cannot = (
                f"cannot serve the bench upstream on {args.upstream_bind}: {e}; grant "
                "CAP_NET_BIND_SERVICE or forward 443 to --upstream-bind"
            )
            yield held.cannot
            return
        yield ""


async def upstream_probe() -> str | None:
    """Why this host's requests to the upstream's host do not reach the bench upstream:
    any exception the server's own client raises, a TLS or a refused egress among them,
    or an answer without `MARKER`. The client is closed after it, so no pool outlives
    the check."""
    from server.clients import _http
    from server.clients.notion import API_VERSION

    try:
        r = await _http.get_client().get(
            f"https://{HOST}/v1/users/me",
            headers={"Authorization": f"Bearer {INTEGRATION_TOKEN}", "Notion-Version": API_VERSION},
        )
        reached = MARKER in r.headers
        why = "an answer without the bench marker"
    except Exception as e:  # noqa: BLE001 — every failure of the route withholds, named
        reached, why = False, type(e).__name__
    finally:
        await _http.aclose()
    if reached:
        return None
    return (
        f"{HOST} does not reach the bench upstream: {why}; hosts entry, SSL_CERT_FILE or "
        "outbound_hosts_allowlist"
    )


async def _preflight(run: ArmRun, args: argparse.Namespace) -> str | None:
    """The checks the source's arms share, writing nothing: the upstream serves, this host
    reaches it, the `notion` kind's client is configured, the build serves what the arm
    sends, and the workload is the cap in force."""
    held = run.held.get(NAME)
    if not isinstance(held, Held):
        return "the bench upstream is not served"
    if held.cannot:
        return held.cannot
    if why := await upstream_probe():
        return why
    from server.core.errors import ValidationError
    from server.knowledge.app import connected_accounts

    try:
        connected_accounts.client("notion")
    except ValidationError:
        return "the notion kind's client is not configured: connect_notion_*"
    async with client(run, run.admin) as http:
        unbuilt = await probe_built(
            http,
            "knowledge.source.presenter_set",
            {"org": run.org, "source_id": str(uuid.UUID(int=0)), "present": False},
            (),
        ) or await probe_built(
            http,
            "knowledge.source.add",
            # No name, so a build that takes the rest refuses only that, and nothing is added.
            {
                "org": run.org,
                "namespace": OBS_NS,
                "kind": "notion",
                "items": [{"type": "workspace"}],
                "access": "observed",
                "dry_run": True,
            },
            ("access",),
        )
    if unbuilt:
        return unbuilt
    if not args.observed_presenters:
        name = "knowledge_observed_presenters_max"
        try:
            cap = int(await setting_of(run, name))
        except (httpx.HTTPError, LookupError, TypeError, ValueError) as e:
            return f"{name} unread: {e}"
        if cap != held.workload.presenters:
            try:
                held.workload = workload_for(args, cap)
            except ValueError as e:
                return f"the observed workload cannot be built: {e}"
            held.upstream.workload = held.workload
    return None


async def _register(run: ArmRun, http: httpx.AsyncClient) -> str | None:
    made = {"org": run.org, "namespace": OBS_NS, "owner_email": ""}
    r = await http.post("/v1/namespace.register", json=made)
    return None if r.status_code in (200, 409) else f"namespace.register {OBS_NS}: {refusal(r)}"


async def _reusable(run: ArmRun, held: Held) -> bool:
    """Whether an earlier run left this workload's source: its stored items are the
    workload's and every presenter but the late has a presenter row."""
    from server.knowledge.app import mirrors
    from server.knowledge.store import sources as source_store

    src = await source_store.latest_source(run.org, OBS_NS, SOURCE_NAME)
    mirror = await mirrors.live_mirror(run.org, OBS_NS)
    if src is None or not src.active or not mirror:
        return False
    params = {"org": run.org, "mirror": mirror, "id": src.source_id}
    stored = await read(run.ch, LIVE_ITEMS_SQL, params, "setup", "reuse")
    rows = await read(run.ch, PRESENTERS_SQL, params, "setup", "reuse")
    return int(stored[0]["n"]) == held.workload.items and len(rows) >= (
        held.workload.presenters - len(held.late)
    )


async def _add_source(run: ArmRun, held: Held, args: argparse.Namespace) -> str | None:
    """The source added by the collection admin, and the deployment's route to the bench
    upstream proved by the add's probe; why not, else None. A source an earlier run added
    is kept."""
    assert held.admin is not None
    before = held.upstream.count("search", INTEGRATION_TOKEN)
    body = {
        "org": run.org,
        "namespace": OBS_NS,
        "name": SOURCE_NAME,
        "kind": "notion",
        "items": [{"type": "workspace"}],
        "access": "observed",
        "credential": INTEGRATION_TOKEN,
        "kind_options": {"listing_cadence_s": args.observed_cadence_s},
    }
    headers = {**await held.admin.headers(ADMIN_EMAIL), **request_headers(held, "setup", "add")}
    async with client(run, headers) as http:
        r = await http.post("/v1/knowledge.source.add", json=body)
    if r.status_code == 409 and "already_registered" in r.text:
        return None
    if not r.is_success:
        return f"knowledge.source.add answered {refusal(r)}"
    if held.upstream.count("search", INTEGRATION_TOKEN) <= before:
        return "the deployment's requests do not reach the bench upstream"
    return None


async def _source(run: ArmRun, held: Held) -> str | None:
    """The source's id, notice version and cadence, and its collection's mirror."""
    from server.knowledge.app import mirrors, observed_cadence
    from server.knowledge.store import sources as source_store

    assert held.admin is not None
    headers = {**await held.admin.headers(ADMIN_EMAIL), **request_headers(held, "setup", "list")}
    async with client(run, headers) as http:
        r = await http.post(
            "/v1/knowledge.source.list",
            json={"org": run.org, "namespace": OBS_NS, "presentable": True},
        )
    if not r.is_success:
        return f"knowledge.source.list answered {refusal(r)}"
    found = [s for s in _answer(r).get("presentable") or [] if s.get("name") == SOURCE_NAME]
    if not found:
        return f"{SOURCE_NAME} is not presentable on {OBS_NS}"
    held.source_id, held.notice_version = str(found[0]["id"]), int(found[0]["notice_version"])
    src = await source_store.latest_source(run.org, OBS_NS, SOURCE_NAME)
    if src is None:
        return f"{SOURCE_NAME} is not registered on {OBS_NS}"
    held.cadence_s = observed_cadence.cadence_of(src)
    held.mirror = await mirrors.live_mirror(run.org, OBS_NS)
    return None if held.mirror else f"{OBS_NS} has no live mirror"


async def connect(run: ArmRun, held: Held, presenters: Sequence[int]) -> tuple[dict[int, str], int]:
    """Each presenter's current connection id, written as a first connection is when they
    have none, kept when it is active, holds a credential and holds its generation fence,
    and replaced as a reconnect replaces it otherwise; and the count of those whose fence
    another generation holds, which are left as they are."""
    from server.core.errors import ValidationError
    from server.core.secrets_at_rest import seal
    from server.knowledge.app import connected_accounts as ca
    from server.knowledge.domain.connected_accounts import CREDENTIAL_PURPOSE, ConnectedAccount
    from server.knowledge.store import connected_accounts as store

    assert held.people is not None
    people, w = held.people, held.workload
    ids: dict[int, str] = {}
    other = 0
    gate = asyncio.Semaphore(CONNECT_CONCURRENCY)

    def account(subject: str, p: int, connection_id: str) -> ConnectedAccount:
        return ConnectedAccount(
            run.org,
            subject,
            "notion",
            connection_id,
            credential_enc=seal(CREDENTIAL_PURPOSE, w.credential(p)),
            active=True,
            connected_at=datetime.now(UTC),
        )

    async def one(p: int) -> None:
        nonlocal other
        subject = people.subject(w.email(p))
        async with gate, ca.account_lease(run.org, subject, "notion"):
            current = await store.get(run.org, subject, "notion")
            if current is None:
                new = ca._next_connection()
                await ca._move_fence(None, new)
                await store.put(account(subject, p, new))
                ids[p] = new
                return
            if current.active and current.credential_enc and await ca._fence_current(current):
                ids[p] = current.connection_id
                return
            try:
                ended = await ca._stop_locked(current, strict=True, revoked=False)
            except ValidationError:
                other += 1
                return
            replaced = account(subject, p, ca._next_connection(ended.connection_id))
            await store.put(replaced)
            await ca._move_fence(ended.connection_id, replaced.connection_id)
            ids[p] = replaced.connection_id

    await asyncio.gather(*(one(p) for p in presenters))
    return ids, other


async def current_ids(run: ArmRun, held: Held, presenters: Sequence[int]) -> dict[int, str]:
    """Each presenter's connection id as an earlier run left it, written nowhere."""
    from server.knowledge.store import connected_accounts as store

    assert held.people is not None
    out = {}
    for p in presenters:
        account = await store.get(run.org, held.people.subject(held.workload.email(p)), "notion")
        if account is not None:
            out[p] = account.connection_id
    return out


async def seed_presenters(
    run: ArmRun, held: Held, ids: Mapping[int, str], presenters: Sequence[int]
) -> int:
    """A presenter row for each of `presenters` whose row is missing or names another
    connection than theirs, through the presenter row builder, in batches of
    `PRESENTER_BATCH`; the rows written."""
    from server.knowledge.domain.observed import PresenterState
    from server.knowledge.store import presenters as store

    assert held.people is not None
    prior = {r.person: r for r in await store.source_rows(run.org, held.source_id)}
    rows = []
    for p in presenters:
        subject = held.people.subject(held.workload.email(p))
        was = prior.get(subject)
        if p not in ids or (was is not None and was.connection_id == ids[p]):
            continue
        rows.append(
            store.presenter_row(
                run.org,
                OBS_NS,
                held.source_id,
                subject,
                connection_id=ids[p],
                consented_at=datetime.now(UTC),
                notice_version=held.notice_version,
                version=store.next_version(was),
                state=PresenterState.PRESENTING,
            )
        )
    for at in range(0, len(rows), PRESENTER_BATCH):
        await store.write(rows[at : at + PRESENTER_BATCH])
    return len(rows)


async def unavailable(run: ArmRun, held: Held, presenters: Sequence[int]) -> int:
    """The presenters whose connection `available()` does not answer usable."""
    from server.knowledge.app import connected_accounts as ca
    from server.knowledge.store import connected_accounts as store

    assert held.people is not None
    out = 0
    for p in presenters:
        account = await store.get(run.org, held.people.subject(held.workload.email(p)), "notion")
        out += account is None or not await ca.available(account)
    return out


async def present(run: ArmRun, held: Held, p: int, on: bool, step: str) -> httpx.Response:
    assert held.people is not None
    email = held.workload.email(p)
    body: dict[str, Any] = {"org": run.org, "source_id": held.source_id, "present": on}
    if on:
        body["notice_version"] = held.notice_version
    headers = {**await held.people.headers(email), **request_headers(held, step, "present")}
    async with client(run, headers) as http:
        return await http.post("/v1/knowledge.source.presenter_set", json=body)


async def readers_present(run: ArmRun, held: Held, ids: Mapping[int, str]) -> str | None:
    """Each reader presenting on their current connection, stopped first when they present
    on another; each late presenter stopped when an earlier run left them presenting."""
    from server.knowledge.store import presenters as store

    assert held.people is not None
    rows = {r.person: r for r in await store.source_rows(run.org, held.source_id)}
    steps: list[tuple[int, bool]] = []
    for p in held.readers:
        was = rows.get(held.people.subject(held.workload.email(p)))
        on = was is not None and was.state != "stopped"
        if on and was is not None and was.connection_id == ids.get(p):
            continue
        steps += [(p, False)] if on else []
        steps.append((p, True))
    for p in held.late:
        was = rows.get(held.people.subject(held.workload.email(p)))
        if was is not None and was.state != "stopped":
            steps.append((p, False))
    for p, on in steps:
        r = await present(run, held, p, on, "setup")
        if not r.is_success:
            return (
                f"knowledge.source.presenter_set for {held.workload.email(p)} answered {refusal(r)}"
            )
    return None


async def first_ingest(
    run: ArmRun, held: Held, deadline_s: float = FIRST_INGEST_MAX_S
) -> str | None:
    """Wait for a completed listing of every presenter but the late, which the first pass
    gives: it fetches and embeds every item once."""
    assert held.people is not None
    started = time.monotonic()
    late = {held.people.subject(held.workload.email(p)) for p in held.late}
    params = {"org": run.org, "id": held.source_id}
    while True:
        rows = await read(run.ch, PRESENTERS_SQL, params, "setup", "first-ingest")
        waiting = [
            r
            for r in rows
            if str(r["person"]) not in late
            and r["state"] == "presenting"
            and int(r["listed_ms"]) <= 0
        ]
        if rows and not waiting:
            held.first_ingest_s = round(time.monotonic() - started, 1)
            return None
        if time.monotonic() - started > deadline_s:
            return (
                f"the first ingest did not end within {deadline_s:,.0f} s: "
                f"{len(waiting)} presenters unlisted"
            )
        await asyncio.sleep(POLL_S)


async def _setup(run: ArmRun, args: argparse.Namespace) -> str | None:
    """The source's arms' setup, once a run, with the mix stopped (module docstring)."""
    from server.core import pg
    from server.core.ch import get_client

    held = held_of(run)
    server = get_client()
    await server.connect()
    try:
        return await _set_up(run, args, held)
    except PeopleRefused as e:
        return str(e)
    finally:
        await server.disconnect()
        if pg.enabled():
            await pg.close_pool()


async def _set_up(run: ArmRun, args: argparse.Namespace, held: Held) -> str | None:
    w = held.workload
    sampled = [*held.readers, *held.late]
    async with client(run, run.admin) as http:
        if why := await _register(run, http):
            return why
    held.reused = bool(args.observed_reuse) and await _reusable(run, held)
    # Reused, only the people the arms act as or read the listings of: the sampled, who
    # sign in, and those the latest-listing check reads, whose accounts exist.
    named = {*sampled, *w.latest_sample()} if held.reused else range(w.presenters)
    emails = [w.email(p) for p in sorted(named)]
    held.people = await bench_people(
        run, emails, {OBS_NS: "viewer"}, sign_in={w.email(p) for p in sampled}
    )
    held.admin = await bench_people(run, [ADMIN_EMAIL], {OBS_NS: "admin"})
    if not held.reused and (why := await _add_source(run, held, args)):
        return why
    if why := await _source(run, held):
        return why
    if held.reused:
        ids = await current_ids(run, held, sampled)
    else:
        every = list(range(w.presenters))
        ids, other = await connect(run, held, every)
        if other:
            return f"presenter connections held by another generation: {other}; use a new bench org"
        sampled_set = set(sampled)
        await seed_presenters(run, held, ids, [p for p in every if p not in sampled_set])
    if n := await unavailable(run, held, held.readers):
        return f"presenter connections unavailable: {n}"
    if why := await readers_present(run, held, ids):
        return why
    if why := await first_ingest(run, held):
        return why
    held.set_up = True
    return None


async def _teardown(run: ArmRun, args: argparse.Namespace) -> Row:
    """The source removed and each presenter's `viewer` on the collection revoked; the
    collection admin's `admin` kept, since the collection's last admin cannot be revoked."""
    held = held_of(run)
    revoked, refused = 0, []
    async with client(run, run.admin) as http:
        r = await http.post(
            "/v1/knowledge.source.remove",
            json={"org": run.org, "namespace": OBS_NS, "name": SOURCE_NAME},
        )
        removed = r.is_success
        for p in range(held.workload.presenters):
            body = {
                "org": run.org,
                "namespace": OBS_NS,
                "subject": held.workload.email(p),
                "role": "viewer",
            }
            g = await http.post("/v1/grants.revoke", json=body)
            if g.is_success:
                revoked += 1
            else:
                refused.append(f"{body['subject']}: {call_outcome(g)}")
    return {
        "source_removed": removed,
        "revoked": revoked,
        "refused": refused[:20],
        "kept": [f"{ADMIN_EMAIL} admin on {OBS_NS}"],
    }


OBSERVED: Final = Shared(NAME, serve, _preflight, _setup, _teardown)


# --- the observed arm ---------------------------------------------------------------------


@dataclass
class Observed:
    """One measure of the observed arm: what its steps read and found."""

    run: ArmRun
    held: Held
    result: ArmResult
    deadline: float  # monotonic: the end of the arm's window
    done: asyncio.Event = field(default_factory=asyncio.Event)
    reads: Reads = field(default_factory=Reads)

    @property
    def params(self) -> dict[str, Any]:
        return {"org": self.run.org, "id": self.held.source_id}

    def turns_params(self, started: float, ended: float) -> dict[str, Any]:
        return {
            **self.params,
            "op": f"worker.{LISTING_WORKER}.turn",
            "s": int(started * 1000),
            "u": int(ended * 1000) + 60_000,
        }

    def subject(self, p: int) -> str:
        assert self.held.people is not None
        return self.held.people.subject(self.held.workload.email(p))

    async def rows(self, step: str) -> list[Row]:
        return await read(self.run.ch, PRESENTERS_SQL, self.params, NAME, step)

    async def until(self, ready: Callable[[], Awaitable[bool]], every: float) -> bool:
        """Wait for `ready`, read every `every` seconds, up to the window's end."""
        while not await ready():
            if time.monotonic() + every > self.deadline:
                return False
            await asyncio.sleep(every)
        return True

    def late_subjects(self) -> set[str]:
        return {self.subject(p) for p in self.held.late}

    async def precondition(self) -> str | None:
        """Every presenter but the late present and not stopped before T0."""
        rows = await self.rows("precondition")
        late = self.late_subjects()
        kept = [r for r in rows if str(r["person"]) not in late]
        stopped = sum(r["state"] == "stopped" for r in kept)
        expected = self.held.workload.presenters - len(self.held.late)
        self.result.measured.update(presenters=expected, stopped=stopped)
        if len(kept) - stopped >= expected:
            return None
        missing = max(0, expected - len(kept))
        return (
            f"presenters stopped by the listing pass: {stopped}; presenters seeded short: {missing}"
        )

    async def wait_t0(self) -> float | None:
        """T0: the first listing request under a presenter's credential from now, waited
        for at most a cadence and `ROUTE_S`."""
        up = self.held.upstream
        base = up.presenter_requests("search")
        until = time.monotonic() + min(
            self.held.cadence_s + ROUTE_S, self.deadline - time.monotonic()
        )
        while time.monotonic() < until:
            if up.presenter_requests("search") > base:
                return time.time()
            await asyncio.sleep(1.0)
        return None

    async def first_pass(self, t0: float) -> None:
        up = self.held.upstream
        asked = {r: up.presenter_requests(r) for r in ("search", "page", "blocks")}
        samples: list[tuple[float, int]] = []

        async def done() -> bool:
            n = pending(await self.rows("pass"), int(t0 * 1000))
            samples.append((time.time(), n))
            return n == 0

        await self.until(done, POLL_S)
        ended = samples[-1][0]
        pass_s = pass_seconds(samples, t0)
        cadence = self.held.cadence_s
        turns = await read(self.run.ch, TURNS_SQL, self.turns_params(t0, ended), NAME, "pass-spend")
        self.result.measured.update(
            cadence_s=cadence,
            pass_s=pass_s,
            pending_by_minute=[n for _t, n in samples],
            listing_requests={r: up.presenter_requests(r) - n for r, n in asked.items()},
            spend_usd=round(sum(float(t["usd"]) for t in turns), 4),
        )
        if pass_s is None:
            self.result.miss(
                f"the pass from T0 did not end within the window (cadence {cadence} s)"
            )
        elif pass_s > cadence:
            self.result.miss(f"pass {pass_s} s > cadence {cadence} s")

    async def next_pass(self, step: str) -> float | None:
        """Wait until every presenting person but the late has listed again; its end."""
        snapshot = complete_passes(await self.rows(step), self.late_subjects())

        async def done() -> bool:
            return passed(snapshot, await self.rows(step))

        return time.time() if await self.until(done, POLL_S) else None

    async def check_latest(self) -> None:
        """`LATEST_SAMPLE` presenters' stored listings hold exactly their listing's
        addresses; checked again once after `LATEST_RETRY_S`, since an earlier listing's
        rows are deleted asynchronously."""
        w = self.held.workload
        chosen = w.latest_sample()

        async def check() -> tuple[int, int]:
            rows = {str(r["person"]): str(r["complete_pass"]) for r in await self.rows("latest")}
            extra = missing = 0
            for p in chosen:
                subject = self.subject(p)
                params = {"org": self.run.org, "id": self.held.source_id, "person": subject}
                stored = await asyncio.to_thread(listing_rows, self.run.ch, params)
                e, m = latest_only(stored, rows.get(subject, ""), set(w.listing(p)))
                extra, missing = extra + e, missing + m
            return extra, missing

        extra, missing = await check()
        if extra:
            await asyncio.sleep(LATEST_RETRY_S)
            extra, missing = await check()
        self.result.measured["latest_only"] = {
            "checked": len(chosen),
            "extra": extra,
            "missing": missing,
        }
        if extra or missing:
            self.result.miss(
                f"stored listings: {extra} rows of no current listing, {missing} missing"
            )

    async def check_access_sets(self) -> None:
        """The distinct presenter sets of the mirror's live copies against the workload's,
        with the copies' unstamped vector rows reported."""
        w = self.held.workload
        presenting = set(range(w.presenters)) - set(self.held.late)
        expected = w.stored_sets(presenting)
        stored = await access_set_count(self.run, self.held.mirror)
        mirror = {"org": self.run.org, "mirror": self.held.mirror}
        stamped = await read(self.run.ch, UNSTAMPED_SQL, mirror, NAME, "access-sets")
        self.result.measured["access_sets"] = {
            "generated": w.access_sets,
            "expected": expected,
            "stored": stored,
            "unstamped": int(stamped[0]["unstamped"]) if stamped else 0,
        }
        if stored != expected:
            self.result.miss(
                f"stored lists differ from the listings: {stored} sets, {expected} expected"
            )

    async def late_presents(self, readable: dict[str, float | None]) -> None:
        """The late present one every `LATE_EVERY_S`; each one's time from its present to
        the first search of theirs that returns an item of their listing."""
        w = self.held.workload
        rng = random.Random(f"{w.seed}:readable")

        async def one(k: int, p: int) -> None:
            await asyncio.sleep(k * LATE_EVERY_S)
            email = w.email(p)
            item = rng.choice(w.listing(p))
            readable[email] = None
            sent = time.monotonic()
            r = await present(self.run, self.held, p, True, "late")
            if not r.is_success:
                self.result.miss(f"the present of {email} answered {refusal(r)}")
                return
            query = item_query(w.seed, item)

            async def found() -> bool:
                headers = await self.held.headers(p, NAME, "readable")
                async with client(self.run, headers) as http:
                    got = await http.post("/v1/search.query", json=obs_search(self.run, query))
                return got.is_success and item in hit_items(_answer(got))

            if await self.until(found, READABLE_POLL_S):
                readable[email] = round(time.monotonic() - sent, 1)

        await asyncio.gather(*(one(k, p) for k, p in enumerate(self.held.late)))

    async def check_rewrites(self, started: float, ended: float) -> None:
        """The rows the listing worker wrote over the changed pass, against the items whose
        presenter set changed: the workload's changes and the late presenters' items."""
        w = self.held.workload
        ch = self.run.ch
        cluster = await asyncio.to_thread(log_cluster, ch, self.run.env)
        await asyncio.to_thread(functools.partial(flush_logs, ch, log="query_log", cluster=cluster))
        turns = await read(ch, TURNS_SQL, self.turns_params(started, ended), NAME, "rewrites")
        tags = {f"worker.{LISTING_WORKER}:{self.held.source_id}"}
        tags.update(f"worker.{LISTING_WORKER}.turn {t['turn']}" for t in turns)
        logged = await read(
            ch,
            rewrites_sql(cluster),
            {"s": int(started), "u": int(ended) + 1, "tables": list(REWRITE_TABLES)},
            NAME,
            "rewrites",
        )
        written = rewrites(logged, tags)
        late_items = {i for p in self.held.late for i in w.listing(p)}
        bound = len(w.items_changed | late_items)
        documents = written["loom.documents"]
        # Under the Postgres authority the copies' ClickHouse rows are written by the
        # publication, not by the listing worker's statements: reported, not judged.
        judged = not pg_authority()
        self.result.measured["rewrites"] = {
            "documents": documents,
            "chunks": written["loom.chunks"],
            "chunk_ivf": written["loom.chunk_ivf"],
            "per_change": round(documents / CHANGED, 1),
            "changed_items": w.changed_items,
            "late_items": len(late_items),
            "judged": judged,
        }
        if judged and documents > bound:
            self.result.miss(f"list rewrites {documents} > {bound} items whose set changed")

    async def mirror_reads(self) -> None:
        """The reading presenters' searches, round robin, at the mix's permission-filtered
        search rate, until the steps end."""
        w = self.held.workload
        readers = list(self.held.readers)
        rate = self.run.entry_rate("search.permissioned")
        if rate <= 0 or not readers:
            return
        rng = random.Random(f"{w.seed}:reads")
        span = max(self.deadline - time.monotonic(), 1.0)
        times = [k / rate for k in range(int(span * rate))]
        queries = [ds.query_text(rng) for _ in times]

        async def send(i: int) -> None:
            p = readers[i % len(readers)]
            headers = await self.held.headers(p, NAME, "reads")
            t = time.perf_counter()
            try:
                async with client(self.run, headers) as http:
                    r: httpx.Response | None = await http.post(
                        "/v1/search.query", json=obs_search(self.run, queries[i])
                    )
            except httpx.HTTPError:
                r = None
            self.reads.calls += 1
            if r is None or not r.is_success:
                self.reads.errors += 1
                return
            self.reads.ms.append((time.perf_counter() - t) * 1000)
            self.reads.leaks += leaked(w, p, _answer(r))

        await open_loop_at(times, 64, send, span_s=span, stop=self.done)

    async def steps(self) -> None:
        held, result = self.held, self.result
        try:
            t0 = await self.wait_t0()
            if t0 is None:
                result.withheld = (
                    "the deployment's listing requests do not reach the bench upstream"
                )
                return
            await self.first_pass(t0)
            if await self.next_pass("second-pass") is None:
                result.miss("the second pass did not end within the window")
                return
            await self.check_latest()
            await self.check_access_sets()
            held.upstream.workload = held.workload.with_changes(held.workload.seed + 1)
            changed_from = time.time()
            readable: dict[str, float | None] = {}
            late = asyncio.create_task(self.late_presents(readable))
            changed_to = await self.next_pass("changed-pass")
            if changed_to is None:
                result.miss("the pass after the changes did not end within the window")
            else:
                await self.check_rewrites(changed_from, changed_to)
            await late
            figures, misses = readable_misses(readable)
            result.measured["readable_s"] = figures
            for m in misses:
                result.miss(m)
        finally:
            self.done.set()

    async def both(self) -> None:
        await asyncio.gather(self.steps(), self.mirror_reads())


def pg_authority() -> bool:
    """Whether the deployment, whose settings this process reads, keeps live documents
    under the Postgres authority."""
    from server.core import pg

    return pg.enabled()


async def access_set_count(run: ArmRun, mirror: str) -> int:
    """The distinct presenter set ids of `mirror`'s live copies, read under the
    deployment's authority."""
    if not pg_authority():
        rows = await read(
            run.ch, ACCESS_SETS_CH, {"org": run.org, "mirror": mirror}, NAME, "access-sets"
        )
        return int(rows[0]["n"]) if rows else 0
    import asyncpg

    from server.settings import settings

    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        return await pg_access_set_count(conn, run.org, mirror)
    finally:
        await conn.close()


async def pg_access_set_count(conn: Any, org: str, mirror: str) -> int:
    return int(await conn.fetchval(ACCESS_SETS_PG, org, mirror) or 0)


async def server_versions(run: ArmRun) -> Any:
    async with client(run) as http:
        try:
            return _answer(await http.get("/v1/health")).get("version")
        except httpx.HTTPError as e:
            return type(e).__name__


def _ready(run: ArmRun) -> Held | str:
    try:
        held = held_of(run)
    except PeopleRefused as e:
        return str(e)
    if not held.set_up:
        return held.cannot or "the observed setup did not run"
    return held


async def measure_observed(run: ArmRun, args: argparse.Namespace) -> Row:
    """The observed arm's row (module docstring)."""
    held = _ready(run)
    if isinstance(held, str):
        return withheld_row(held)
    result = ArmResult()
    seconds = OBSERVED_CADENCES * held.cadence_s
    obs = Observed(run, held, result, time.monotonic() + seconds)
    # Before the window, so a short source spends no mix time.
    if why := await obs.precondition():
        result.withheld = why
        return result.row()
    obs.deadline = time.monotonic() + seconds
    window, _ = await run.mix_window(NAME, seconds, obs.both)
    w = held.workload
    result.measured.update(
        items=w.items,
        reads=obs.reads.figures(),
        first_ingest_s=held.first_ingest_s,
        reused=held.reused,
        server_version=await server_versions(run),
    )
    reads = obs.reads
    if reads.ms and _pct(reads.ms, 0.95) > MIRROR_P95_MS:
        result.miss(f"mirror read p95 {round(_pct(reads.ms, 0.95))} ms > {MIRROR_P95_MS} ms")
    if reads.leaks:
        result.miss(f"observed item served to a presenter whose listing lacks it: {reads.leaks}")
    if why := window.invalid:
        result.unresolved.append(why)
    return result.row()


async def _observed_preflight(run: ArmRun, args: argparse.Namespace) -> str | None:
    """Nothing past the checks the source's arms share (`OBSERVED`)."""
    return None


OBSERVED_ARM: Final = Arm(
    _observed_preflight,
    measure_observed,
    lambda args: OBSERVED_CADENCES * args.observed_cadence_s,
    OBSERVED,
)


# --- the recheck arm ----------------------------------------------------------------------


async def _recheck_preflight(run: ArmRun, args: argparse.Namespace) -> str | None:
    """The deployment rechecks at least `RECHECK_ITEMS` hits, and the build takes the
    field."""
    name = "knowledge_search_recheck_max_items"
    try:
        most = int(await setting_of(run, name))
    except (httpx.HTTPError, LookupError, TypeError, ValueError) as e:
        return f"{name} unread: {e}"
    if most < RECHECK_ITEMS:
        return f"{name} is {most}, below {RECHECK_ITEMS}"
    body = {
        "org": run.org,
        "namespace": OBS_NS,
        "query": "probe",
        "top_k": 1,
        "recheck_permissions": RECHECK_ITEMS,
    }
    async with client(run, run.admin) as http:
        return await probe_built(http, "search.query", body, ("recheck_permissions",))


def clamped(answer: Mapping[str, Any]) -> bool:
    """Whether the answer served `recheck_permissions` below what was asked."""
    return any(
        isinstance(a, dict)
        and a.get("field") == "recheck_permissions"
        and a.get("served") != RECHECK_ITEMS
        for a in answer.get("applied") or []
    )


def judge_recheck(
    paired: Paired,
    slow: Callable[[int], bool],
    listed: Callable[[int, int], bool],
    readers: Sequence[int],
) -> tuple[dict[str, Any], list[str]]:
    """The recheck arm's figures and misses from its pairs (`documents_scale_arms.Paired`)."""
    misses: list[str] = []
    clamps = dropped = over = 0
    for i, (a, b) in enumerate(paired.sent):
        if not (a.ok and b.ok):
            continue
        rechecked, plain = hit_items(_answer(a.response)), hit_items(_answer(b.response))
        clamps += clamped(_answer(a.response))
        top = plain[:RECHECK_ITEMS]
        over += any(slow(item) for item in {*top, *rechecked[:RECHECK_ITEMS]})
        p = readers[i % len(readers)]
        dropped += sum(1 for item in top if listed(p, item) and item not in rechecked)
    if clamps:
        misses.append(f"recheck_permissions clamped below {RECHECK_ITEMS} on {clamps} calls")
    if paired.delta_ms > RECHECK_ADDED_P95_MS:
        misses.append(f"recheck adds {paired.delta_ms} ms at p95 > {RECHECK_ADDED_P95_MS} ms")
    if dropped:
        misses.append(f"recheck dropped an admitted item: {dropped}")
    figures = {
        "pairs": paired.calls,
        "judged": paired.judged,
        "over_upstream_p95": over,
        "p95_rechecked_ms": paired.p95_a_ms,
        "p95_plain_ms": paired.p95_b_ms,
        "delta_ms": paired.delta_ms,
        "errors_rechecked": paired.errors_a,
        "errors_plain": paired.errors_b,
        "clamped": clamps,
        "dropped": dropped,
    }
    return figures, misses


async def measure_recheck(run: ArmRun, args: argparse.Namespace) -> Row:
    """Paired searches over the collection from the reading presenters, with
    `recheck_permissions: 10` and with 0, the same query in each pair."""
    held = _ready(run)
    if isinstance(held, str):
        return withheld_row(held)
    w = held.workload
    readers = list(held.readers)
    rng = random.Random(f"{w.seed}:recheck")
    queries = [ds.query_text(rng) for _ in range(PAIRS)]

    def slow(item: int) -> bool:
        return w.latency_ms(item) > UPSTREAM_P95_MS

    def sender(recheck: int) -> Callable[[int], Awaitable[httpx.Response]]:
        async def send(i: int) -> httpx.Response:
            p = readers[i % len(readers)]
            headers = await held.headers(p, "recheck", "pair")
            async with client(run, headers) as http:
                return await http.post(
                    "/v1/search.query",
                    json=obs_search(
                        run, queries[i], top_k=RECHECK_ITEMS, recheck_permissions=recheck
                    ),
                )

        return send

    def judged(i: int, a: Sent, b: Sent) -> bool:
        items = {
            *hit_items(_answer(a.response))[:RECHECK_ITEMS],
            *hit_items(_answer(b.response))[:RECHECK_ITEMS],
        }
        return not any(slow(item) for item in items)

    async def pairs() -> Paired:
        return await paired_delta(
            sender(RECHECK_ITEMS), sender(0), pairs=PAIRS, rate=PAIR_RATE, judged=judged
        )

    window, paired = await run.mix_window("recheck", 2 * PAIRS / PAIR_RATE, pairs)
    result = ArmResult()
    figures, misses = judge_recheck(paired, slow, w.lists, readers)
    result.measured.update(figures)
    for m in misses:
        result.miss(m)
    if why := window.invalid:
        result.unresolved.append(why)
    return result.row()


RECHECK_ARM: Final = Arm(
    _recheck_preflight, measure_recheck, lambda args: 2 * PAIRS / PAIR_RATE, OBSERVED
)


def add_args(parser: argparse.ArgumentParser) -> None:
    """The flags of the source's arms."""
    parser.add_argument(
        "--observed-items",
        type=int,
        default=ITEMS,
        help="items of the observed source: the census item count of the kind",
    )
    parser.add_argument(
        "--observed-access-sets",
        type=int,
        help="distinct presenter sets of its items; default the presenters / 25",
    )
    parser.add_argument(
        "--observed-presenters",
        type=int,
        help="presenters; default the deployment's knowledge_observed_presenters_max",
    )
    parser.add_argument(
        "--observed-cadence-s",
        type=int,
        default=CADENCE_S,
        help="the source's listing cadence, which the deployment clamps to its bounds",
    )
    parser.add_argument(
        "--observed-reuse",
        action="store_true",
        help="reuse the source, people and presenters an earlier run with this workload left",
    )
    parser.add_argument(
        "--observed-teardown",
        action="store_true",
        help="remove the source and revoke the presenters' grants after the arms",
    )
    parser.add_argument(
        "--upstream-bind",
        default="0.0.0.0:443",
        help="where the bench upstream listens: port 443 of the host the deployment "
        "resolves api.notion.com to reaches it",
    )
    parser.add_argument(
        "--upstream-cert", help="the bench upstream's certificate for api.notion.com"
    )
    parser.add_argument("--upstream-key", help="that certificate's key")


__all__ = [
    "ACCESS_SETS_CH",
    "ACCESS_SETS_PG",
    "INTEGRATION_TOKEN",
    "OBSERVED",
    "OBSERVED_ARM",
    "RECHECK_ARM",
    "ObservedWorkload",
    "add_args",
    "item_text",
    "rewrites",
]
