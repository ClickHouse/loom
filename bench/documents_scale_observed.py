"""The observed and recheck arms of the documents load test (`documents_scale_load --arms`).

`observed` runs one observed `notion` source at the presenter cap
(`knowledge_observed_presenters_max`) over `--observed-items` items, every presenter's
listing, at most `LISTING_SAMPLE_MAX` items, served by the bench upstream
(`bench/notion_upstream.py`), under the load mix at the design rate. Over four cadences it
measures:

- pass duration: from the first listing request once nobody is due a listing, the start of
  the first pass to start after the arm does (T0), until no presenting person's last
  complete listing is older than T0, judged against the cadence;
- latest listing only: after the second pass, each of `LATEST_SAMPLE` presenters' stored
  listing holds exactly what the upstream lists to them, and nothing of an earlier listing;
- distinct access sets: the presenter set ids of the mirror's live copies, against the sets
  the workload's presenting people make, read at once after the second pass;
- list rewrites: the copies the mirror writes over the pass after `CHANGED` presenters'
  listings change, read from its `loom.documents` rows by version, against the items whose
  presenter set changed, with the late presenters' items counted apart: a lower bound,
  since a merge keeps each copy's newest version alone;
- mirror reads: the permission-filtered p95 of the reading presenters' searches, and no hit
  outside the searching presenter's listing;
- presenting to readable: the time from each late presenter's present to the first search
  of theirs that returns an item of their listing, its p95 judged.

`recheck` sends paired `search.query` calls with `recheck_permissions: 10` and with 0 and
judges what the recheck adds to the p95, over the pairs whose top hits the build rechecked:
a hit it could not recheck is named in `coverage.recheck_unavailable`.

Both arms read one setup (`OBSERVED`), run once with the mix stopped: the presenters'
accounts and grants, the source, every presenter's connection and presenter row, the
readers' presents and the first ingest. Everything is written in the bench org and kept for
the next run; `--observed-reuse` skips what a matching earlier run left, a kept source is
set to the run's `--observed-cadence-s`, and `--observed-teardown` removes the source and
the presenters' grants after the arms.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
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
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from collections.abc import Set as AbstractSet
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from typing import Any, Final

import httpx

from bench import documents_scale as ds
from bench.documents_scale_arms import (
    PEOPLE_CONCURRENCY,
    Arm,
    ArmResult,
    ArmRun,
    Paired,
    People,
    PeopleRefused,
    Sent,
    Shared,
    bench_people,
    call_misses,
    client,
    grants_call,
    paired_delta,
    probe_built,
    withheld_row,
)
from bench.notion_upstream import HOST, MARKER, NotionUpstream, item_of
from bench.scale_load import _pct, answer_of, call_outcome, is_error, open_loop_at

INTEGRATION_TOKEN: Final = "bench-integration-token"  # the source's credential: one printable word
SAMPLED: Final = 100  # presenters who sign in and keep sessions: half read, half present late
CHANGED: Final = 100  # presenters whose listings change between two passes
CHANGE_ITEMS: Final = 50  # items each of them loses from their team's set, and gains from another
LISTING_SAMPLE_MAX: Final = 10_000  # a presenter's listing: up to this many items
PRESENTING_READABLE_P95_S: Final = 3_600
MIRROR_P95_MS: Final = 2_000  # the permission-filtered search p95
RECHECK_ITEMS: Final = 10  # hits a recheck reads again
RECHECK_ADDED_P95_MS: Final = 1_000
PAIRS: Final = 500
PAIR_RATE: Final = 1.0  # calls a second of the paired stream, both sides together
# The upstream's page-read times, drawn per item. None is past the distribution's own p95,
# so every recheck pair is one where the upstream answers within its p95.
LOOKUP_MS: Final = (40,) * 94 + (400,) * 6
# The share of a pass the bench upstream may spend rendering listing pages: past it, the
# upstream, which shares the bench process with the mix, may set the pass time.
UPSTREAM_BUSY_MAX: Final = 0.5

TEAM_SIZE: Final = 50
SHARED_SHARE: Final = 0.2  # items in every presenter's sets: spaces meant for everyone
ZIPF_S: Final = 1.1  # the skew of the items' sets
ITEMS: Final = 1_000_000
CADENCE_S: Final = 1_800  # the kind's default listing cadence (`LISTING_CADENCE.default`)
CADENCE_OPTION: Final = "listing_cadence_s"  # the kind option that sets it
OBSERVED_CADENCES: Final = 4  # the wait for T0, the pass, the second pass, the changed pass
# A shared collection: a group audience reads collections alone, so the admission arm's
# bot reads the source's items under one only there (`documents_scale_admission`).
OBS_NS: Final = "col-obs"
SOURCE_NAME: Final = "obs-src"
ADMIN_EMAIL: Final = "obs-admin@example.com"
CREDENTIAL_PREFIX: Final = "bench-presenter-"
ITEM_LINES: Final = 3  # body lines of an item's text, after its title
LINE_WORDS: Final = 20

POLL_S: Final = 60.0  # presenter rows are read this often while a pass runs
SPEND_BOOKED_S: Final = 60.0  # a listing turn running as a pass ends has booked its spend by then
READABLE_POLL_S: Final = 30.0
LATE_EVERY_S: Final = 10.0
ROUTE_S: Final = 300.0  # a due presenter's listing is waited for this past a pass's interval
ROUTE_POLL_S: Final = 1.0  # the bench upstream's count is read this often for T0
LATEST_SAMPLE: Final = 200
LATEST_RETRY_S: Final = 60.0  # an earlier listing's rows are deleted asynchronously
PRESENTER_BATCH: Final = 10_000
FIRST_INGEST_MAX_S: Final = 86_400.0
CONNECT_CONCURRENCY: Final = 16
TEARDOWN_REFUSALS: Final = 20  # refused revokes the teardown's report names
# The operation a mirror's listing turn books its spend under, in the mirror's private
# ledger (`loom.agent_events_private`).
LISTING_OP: Final = "worker.knowledge_source_sync"
NAME: Final = "observed"  # the shared setup's name, and its key in `ArmRun.held`

Row = dict[str, Any]


# --- the workload -------------------------------------------------------------------------


def _from(values: Sequence[int], start: int) -> Iterator[int]:
    """`values` from index `start` on. Not `itertools.islice`, which steps through every
    value before `start`: a listing page starts deep in a set of up to a fifth of the
    items, and a pass reads a million pages."""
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
    latest-edit-first order, and holds at most the first `LISTING_SAMPLE_MAX` of its
    sets' items: a set's later items are listed only by the teams whose listing reaches
    them, and an item no team's listing reaches is listed by nobody. `changes`, a seed,
    changes `CHANGED` presenters' listings (`with_changes`); 0 changes none."""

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
    def _cut(self) -> dict[int, int]:
        """Each team whose sets hold more than `LISTING_SAMPLE_MAX` items -> the last item
        its listing holds."""
        cuts = {}
        for t, sets in enumerate(self._team_sets):
            first = list(
                itertools.islice(
                    heapq.merge(*(self._by_set[s] for s in sets)), LISTING_SAMPLE_MAX + 1
                )
            )
            if len(first) > LISTING_SAMPLE_MAX:
                cuts[t] = first[LISTING_SAMPLE_MAX - 1]
        return cuts

    def _reaches(self, team: int, item: int) -> bool:
        """Whether `team`'s listing reaches as far as `item` in its sets' order."""
        cut = self._cut.get(team)
        return cut is None or item <= cut

    def _within(self, s: int, team: int) -> Sequence[int]:
        """The items of set `s` that `team`'s listing reaches."""
        items, cut = self._by_set[s], self._cut.get(team)
        return items if cut is None else items[: _after(items, cut)]

    def _spans(self, s: int) -> Iterator[tuple[int, int, frozenset[int]]]:
        """The runs of set `s`'s items, (lo, hi) positions in `_by_set[s]`, that the same
        teams' listings reach, with those teams."""
        items, teams = self._by_set[s], self._sets[s]
        ends = {len(items)} | {_after(items, self._cut[t]) for t in teams if t in self._cut}
        lo = 0
        for hi in sorted(ends):
            if hi > lo:
                last = items[hi - 1]
                yield lo, hi, frozenset(t for t in teams if self._reaches(t, last))
            lo = hi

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
    def _changes(self) -> dict[int, tuple[frozenset[int], tuple[int, ...]]]:
        """Each changed presenter -> (the items they lost, those they gained, ascending),
        each drawn from what the team's listing reaches."""
        if not self.changes:
            return {}
        rng = random.Random(f"{self.seed}:changes:{self.changes}")
        sampled = {*self._sampled[0], *self._sampled[1]}
        big = [t for t in range(self.teams) if len(self._within(t, t)) >= CHANGE_ITEMS]
        chosen = [p for p in range(self.presenters) if p not in sampled and self.team(p) in big]
        if len(big) < 2 or len(chosen) < CHANGED:
            raise ValueError(
                f"{CHANGED} unsampled presenters in teams of {CHANGE_ITEMS} items or more, "
                "in two teams at least, are needed to change"
            )
        out = {}
        for p in sorted(rng.sample(chosen, CHANGED)):
            t = self.team(p)
            lost = frozenset(rng.sample(self._within(t, t), CHANGE_ITEMS))
            other = rng.choice([u for u in big if u != t])
            gained = sorted(rng.sample(self._within(other, other), CHANGE_ITEMS))
            out[p] = (lost, tuple(gained))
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
        team's. What does not depend on the changes is computed on this one and shared.
        The changes are drawn here, so a workload that cannot make them raises ValueError
        now, not on the upstream's first read of a listing."""
        changed = replace(self, changes=seed)
        for name in ("_sets", "_item_set", "_by_set", "_team_sets", "_cut", "_sampled"):
            changed.__dict__[name] = getattr(self, name)
        _ = changed._changes
        return changed

    def changed(self) -> ObservedWorkload:
        """The workload of the changed pass: `with_changes` by the next seed."""
        return self.with_changes(self.seed + 1)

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

    def _page(self, presenter: int, after: int, n: int) -> list[int]:
        lost, gained = self._changes.get(presenter, (frozenset(), ()))
        t = self.team(presenter)
        base: Iterable[int] = heapq.merge(
            *(_from(self._by_set[s], _after(self._by_set[s], after)) for s in self._team_sets[t])
        )
        if (cut := self._cut.get(t)) is not None:
            base = itertools.takewhile(lambda item: item <= cut, base)
        out: list[int] = []
        for item in heapq.merge(base, _from(gained, _after(gained, after))):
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

    def longest_listing(self) -> int:
        """The items of the longest listing: a team's sets' items, `LISTING_SAMPLE_MAX` at
        most. A change moves as many items into a listing as out of it."""
        return max(
            min(sum(len(self._by_set[s]) for s in sets), LISTING_SAMPLE_MAX)
            for sets in self._team_sets
        )

    def lists(self, presenter: int, item: int) -> bool:
        lost, gained = self._changes.get(presenter, (frozenset(), ()))
        if item in lost:
            return False
        if item in gained:
            return True
        t = self.team(presenter)
        return self._reaches(t, item) and t in self._sets[self._item_set[item]]

    def set_of(self, item: int) -> frozenset[int]:
        """The presenters who list `item`."""
        teams = self._sets[self._item_set[item]]
        listers = {p for t in teams for p in self.members(t) if self.lists(p, item)}
        listers.update(p for p, (_lost, gained) in self._changes.items() if item in gained)
        return frozenset(listers)

    def _groups(self, presenting: AbstractSet[int]) -> Iterator[tuple[frozenset[int], int]]:
        """The items in groups the same people of `presenting` list, as (those people,
        how many items): a run of a set's items the same teams' listings reach, less the
        changed items, each a group of its own."""
        presenting = frozenset(presenting)
        changed = self.items_changed
        for s in range(len(self._sets)):
            items = self._by_set[s]
            for lo, hi, teams in self._spans(s):
                special = [i for i in items[lo:hi] if i in changed] if changed else []
                if len(special) < hi - lo:
                    people = frozenset(p for t in teams for p in self.members(t) if p in presenting)
                    yield people, hi - lo - len(special)
                for i in special:
                    yield self.set_of(i) & presenting, 1

    def stored_sets(self, presenting: AbstractSet[int]) -> int:
        """The distinct presenter sets the items make, counting only `presenting`, of two
        presenters or more: an item only one presenter lists is held back unstored."""
        return len({people for people, _n in self._groups(presenting) if len(people) >= 2})

    def stored_items(self, presenting: AbstractSet[int]) -> int:
        """The items `presenting`'s listings store: those two of them or more list."""
        return sum(n for people, n in self._groups(presenting) if len(people) >= 2)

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
    return bisect.bisect_right(values, after)


def _text_rng(seed: int, item: int) -> random.Random:
    return random.Random(f"{seed}:text:{item}")


def _title(rng: random.Random, item: int) -> str:
    return f"{ds.query_text(rng, 4)} obs{item:07d}"


def item_title(seed: int, item: int) -> str:
    """Item `item`'s title, which names it: the first line of its text, drawn alone, so
    a listing page renders no body."""
    return _title(_text_rng(seed, item), item)


def item_text(seed: int, item: int) -> str:
    """Item `item`'s text: its title (`item_title`), then `ITEM_LINES` lines of corpus
    words drawn with the corpus's skew."""
    rng = _text_rng(seed, item)
    return "\n".join(
        [_title(rng, item), *(ds.query_text(rng, LINE_WORDS) for _ in range(ITEM_LINES))]
    )


def item_query(seed: int, item: int) -> str:
    """The search that should find `item`: its title."""
    return item_title(seed, item)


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


def _hits(answer: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """A search answer's hits, section by section in rank order."""
    for path in _result_paths():
        section, key = path.split(".")
        yield from (answer.get(section) or {}).get(key) or []


def hit_items(answer: Mapping[str, Any]) -> list[int]:
    """The items a search answer's hits name, in rank order; a hit of no item is left out."""
    out: list[int] = []
    for h in _hits(answer):
        item = item_of(str(h.get("source_uri") or ""))
        if item is not None and item not in out:
            out.append(item)
    return out


def rechecked(answer: Mapping[str, Any]) -> bool:
    """Whether a search with `recheck_permissions` rechecked its top hits: it served a hit
    and `coverage.recheck_unavailable` names none of its first `RECHECK_ITEMS`."""
    refs = {str(h.get("ref") or "") for h in itertools.islice(_hits(answer), RECHECK_ITEMS)}
    unavailable = (answer.get("coverage") or {}).get("recheck_unavailable") or []
    return bool(refs) and refs.isdisjoint(unavailable)


def leaked(w: ObservedWorkload, presenter: int, answer: Mapping[str, Any]) -> int:
    """The hits of a presenter's search whose item their listing lacks."""
    return sum(not w.lists(presenter, item) for item in hit_items(answer))


def refusal(r: httpx.Response) -> str:
    """A refused call's code and text."""
    detail = answer_of(r).get("detail")
    message = detail.get("message") if isinstance(detail, dict) else detail
    return f"{call_outcome(r)}: {str(message or r.text)[:300]}"


def refusal_code(r: httpx.Response) -> str:
    """A refused call's `detail.code`, '' when it names none."""
    detail = answer_of(r).get("detail")
    return str(detail.get("code") or "") if isinstance(detail, dict) else ""


# --- statements ---------------------------------------------------------------------------

PRESENTERS_SQL: Final = (
    "SELECT person, state, complete_pass, first_listing_state, "
    "toUnixTimestamp64Milli(last_complete_listing_at) AS listed_ms, "
    "ifNull(toUnixTimestamp64Milli(listing_failed_at), 0) AS failed_ms, listing_requests "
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
# The spend a mirror's listing turns booked to the source over a window.
SPEND_SQL: Final = (
    "SELECT sum(upstream_cost_usd) AS usd FROM loom.agent_events_private "
    "WHERE org = {org:String} AND namespace = {mirror:String} AND operation = {op:String} "
    "AND args['source_id'] = {id:String} "
    "AND ts >= fromUnixTimestamp64Milli({s:Int64}) AND ts <= fromUnixTimestamp64Milli({u:Int64})"
)
# The end of the source's first turn that ended past a time: its record in its home
# collection, written once the turn's copies are.
TURN_ENDED_SQL: Final = (
    "SELECT toUnixTimestamp64Milli(ended_at) AS ended_ms FROM loom.knowledge_source_passes "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_id = {id:String} "
    "AND ended_at > fromUnixTimestamp64Milli({after:Int64}) ORDER BY ended_at LIMIT 1"
)
# The versions the mirror wrote of each copy over a window: a document's version is its
# writer's clock in nanoseconds. The rows are read without FINAL, but a merge keeps each
# copy's newest version alone, so the count is a lower bound: every copy written in the
# window counts once at least, and a second write of one only while its parts are
# unmerged. The chunks are no record of it: a list rewrite keeps the copy's chunks. A
# version written twice, as a delivery under the Postgres authority can, counts once.
REWRITTEN_SQL: Final = (
    "SELECT source_uri, uniqExact(version) AS n FROM loom.documents "
    "WHERE org = {org:String} AND namespace = {mirror:String} "
    "AND version >= {s:UInt64} AND version < {u:UInt64} GROUP BY source_uri"
)
# The chunk and vector rows written for the copies' versions of a window.
CHUNK_ROWS_SQL: Final = (
    "SELECT (SELECT count() FROM loom.chunks WHERE org = {org:String} "
    "AND namespace = {mirror:String} AND doc_version >= {s:UInt64} AND doc_version < {u:UInt64}) "
    "AS chunks, (SELECT count() FROM loom.chunk_ivf WHERE org = {org:String} "
    "AND namespace = {mirror:String} AND doc_version >= {s:UInt64} AND doc_version < {u:UInt64}) "
    "AS chunk_ivf"
)


# --- judging ------------------------------------------------------------------------------


def pending(rows: Iterable[Mapping[str, Any]], before_ms: int) -> int:
    """Presenting people (neither waiting nor stopped) whose last complete listing is
    older than `before_ms`."""
    return sum(r["state"] == "presenting" and int(r["listed_ms"]) < before_ms for r in rows)


def _due_ms(row: Mapping[str, Any], cadence_s: int, now_ms: int) -> int:
    last = max(int(row["listed_ms"]), int(row["failed_ms"]))
    return last + cadence_s * 1000 if last else now_ms


def first_due_ms(
    rows: Iterable[Mapping[str, Any]], leave_out: AbstractSet[str], cadence_s: int, now_ms: int
) -> int:
    """When the first presenting person of `rows` but `leave_out` is due a listing
    (milliseconds since the epoch), as the pass lists them: a cadence after their last
    listing, complete or failed, and at once (`now_ms`) when they have none; a cadence
    from `now_ms` when nobody presents."""
    return min(
        (
            _due_ms(r, cadence_s, now_ms)
            for r in rows
            if r["state"] == "presenting" and str(r["person"]) not in leave_out
        ),
        default=now_ms + cadence_s * 1000,
    )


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


def rewrite_counts(
    rows: Iterable[Mapping[str, Any]], changed: AbstractSet[int], late: AbstractSet[int]
) -> dict[str, int]:
    """The copy versions of `rows` (`source_uri`, `n`) by item: of the `changed` items no
    late presenter lists, of the `late` presenters' items, and of every other item."""
    out = {"changed": 0, "late": 0, "other": 0}
    for r in rows:
        item = item_of(str(r["source_uri"]))
        key = "late" if item in late else "changed" if item in changed else "other"
        out[key] += int(r["n"])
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
        if item is None or str(pass_id) != current or item not in expected:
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
    """The reading presenters' searches: the times of those answered, the errors among
    the rest (`is_error`) and the hits leaked."""

    ms: list[float] = field(default_factory=list)
    errors: int = 0
    leaks: int = 0
    calls: int = 0

    def figures(self) -> dict[str, Any]:
        def q(x: float) -> float | None:
            return round(_pct(self.ms, x), 1) if self.ms else None

        return {
            "calls": self.calls,
            "answered": len(self.ms),
            "errors": self.errors,
            "p50_ms": q(0.5),
            "p95_ms": q(0.95),
            "p99_ms": q(0.99),
            "leaks": self.leaks,
        }

    def misses(self) -> list[str]:
        """The mirror reads' misses: no read answered or too many failing
        (`call_misses`), a p95 past `MIRROR_P95_MS`, and a hit outside the searching
        presenter's listing."""
        out = call_misses("mirror reads", self.calls, len(self.ms), self.errors)
        if self.ms and (p95 := _pct(self.ms, 0.95)) > MIRROR_P95_MS:
            out.append(f"mirror read p95 {round(p95)} ms > {MIRROR_P95_MS} ms")
        if self.leaks:
            out.append(f"observed item served to a presenter whose listing lacks it: {self.leaks}")
        return out


# --- the shared setup ---------------------------------------------------------------------


def _presenters_wanted(args: argparse.Namespace) -> int:
    from server.settings import settings

    return int(args.observed_presenters or settings.knowledge_observed_presenters_max)


def workload_for(args: argparse.Namespace, presenters: int) -> ObservedWorkload:
    """The run's workload. One that cannot make the changed pass's changes (`changed`)
    raises ValueError like one that cannot be built, so the arms are withheld before the
    base schedule."""
    w = ObservedWorkload(
        presenters,
        args.observed_items,
        args.observed_access_sets or presenters // 25,
        seed=args.seed,
    )
    w.changed()
    return w


def cadence_refusal(cadence_s: int) -> str | None:
    """Why the deployment refuses the source a listing cadence of `cadence_s`, read in this
    process as its add reads it: the option's own bounds, then a pass's interval and half
    the listing bound (`observed_cadence.bounds_check`); None when it takes it, and the
    source then lists at that cadence."""
    from server.core.errors import ValidationError
    from server.knowledge.app import observed_cadence
    from server.knowledge.domain import kinds

    try:
        kinds.parse_kind_options("notion", {CADENCE_OPTION: cadence_s}, prior={})
        observed_cadence.bounds_check(cadence_s)
    except ValidationError as e:
        return f"--observed-cadence-s {cadence_s:,}: {e.message}"
    return None


def listing_fit(w: ObservedWorkload, cadence_s: int) -> tuple[bool, str]:
    """Whether the deployment's own rate model (`observed_cadence`), read in this process,
    lists every presenter of `w`, the late included, at `cadence_s`, a cadence the
    deployment takes (`cadence_refusal`), with the figures as text. Each listing is taken
    to send what the server counts on: the longest listing's pages and one more, since a
    listing reads the search's head again once it ends (`notion_paths.list_for`), or the
    pages the stored items take, whichever is more (`requests_each`); at the kind's
    published rate on each presenter's account, since the add declares none. Below the
    smallest cadence the model gives, a pass outlasts the cadence or a late presenter
    waits, never listed."""
    from server.clients import notion
    from server.knowledge.app import notion_paths, observed_cadence
    from server.knowledge.domain import observed

    page, floor = notion_paths.SEARCH_PAGE_SIZE, observed_cadence.cadence_floor_s()
    pages = observed.listing_requests(w.longest_listing(), page) + 1
    requests = observed_cadence.requests_each(pages, w.stored_items(presenting(w)), page)
    rate = notion.DOCUMENTED.rps
    smallest = observed.smallest_cadence_s(
        presenters=w.presenters,
        requests=requests,
        rate_rps=rate,
        floor_s=floor,
        share=observed_cadence.listing_share(),
    )
    return smallest <= cadence_s, (
        f"the deployment lists {w.presenters:,} presenters of {requests:,} requests each, at "
        f"{rate:.2f} a second on each presenter's account, at a cadence of {smallest:,} s "
        f"or more; the source's is {cadence_s:,} s"
    )


def describe(args: argparse.Namespace) -> str:
    """The checks the source's arms share, as the dry run prints them, with the
    deployment's bounds of the cadence (`cadence_refusal`) and its rate model of the
    workload (`listing_fit`)."""
    checks = (
        f"the upstream on {args.upstream_bind}, this host's route to it, the kind's client, "
        "the build serves it, the workload can make its changes, the deployment takes the "
        "cadence and its rate model lists every presenter"
    )
    if why := cadence_refusal(args.observed_cadence_s):
        return f"{checks}; {why}: withheld"
    try:
        w = workload_for(args, _presenters_wanted(args))
    except ValueError as e:
        return f"{checks}; the workload cannot be built: {e}: withheld"
    fits, figures = listing_fit(w, args.observed_cadence_s)
    return f"{checks}; {figures}{'' if fits else ': withheld'}"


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
        workload,
        functools.partial(item_text, workload.seed),
        title=functools.partial(item_title, workload.seed),
        integration_token=INTEGRATION_TOKEN,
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
    sends, the workload is the cap in force and can make its changes (`workload_for`, as
    `serve` built it), the deployment takes the cadence (`cadence_refusal`), so its add
    is never refused once people are written, and its rate model lists every presenter of
    the workload at that cadence (`listing_fit`), so a workload the server would never
    list is withheld at once, not after a day of first ingest."""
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
    if why := cadence_refusal(args.observed_cadence_s):
        return why
    fits, figures = listing_fit(held.workload, args.observed_cadence_s)
    return None if fits else f"{figures}: the source cannot list every presenter at its cadence"


async def _register(run: ArmRun, http: httpx.AsyncClient) -> str | None:
    """The source's collection, made by the admin token and owned by its subject: a later
    run's create answers the same collection (`created: false`) only for that subject,
    and refuses any other's with COLLECTION_NAME_TAKEN, so every run of a bench org sends
    an admin token of one subject."""
    r = await http.post("/v1/collection.create", json={"org": run.org, "namespace": OBS_NS})
    if r.is_success:
        return None
    why = f"collection.create {OBS_NS}: {refusal(r)}"
    if refusal_code(r) == "COLLECTION_NAME_TAKEN":
        why += "; send the admin token of the subject that made it, or use a new bench org"
    return why


def presenting(w: ObservedWorkload) -> set[int]:
    """The presenters who present before the arm's window: every one but the late."""
    return set(range(w.presenters)) - set(w.sampled()[1])


async def _reusable(run: ArmRun, held: Held) -> bool:
    """Whether an earlier run left this workload's source: its stored items are those the
    workload's listings store and every presenter but the late has a presenter row."""
    from server.knowledge.app import mirrors
    from server.knowledge.store import sources as source_store

    src = await source_store.latest_source(run.org, OBS_NS, SOURCE_NAME)
    mirror = await mirrors.live_mirror(run.org, OBS_NS)
    if src is None or not src.active or not mirror:
        return False
    params = {"org": run.org, "mirror": mirror, "id": src.source_id}
    stored = await read(run.ch, LIVE_ITEMS_SQL, params, "setup", "reuse")
    rows = await read(run.ch, PRESENTERS_SQL, params, "setup", "reuse")
    w = held.workload
    return int(stored[0]["n"]) == w.stored_items(presenting(w)) and len(rows) >= (
        w.presenters - len(held.late)
    )


async def _add_source(run: ArmRun, held: Held, args: argparse.Namespace) -> str | None:
    """The source added by the collection admin, and the deployment's route to the bench
    upstream proved by the add's probe of the source's credential; why not, else None. A
    source an earlier run added is kept: the add answers SOURCE_EXISTS, and a
    `knowledge.source.check` of it sends the same probe."""
    assert held.admin is not None
    before = held.upstream.count("search", INTEGRATION_TOKEN)
    named = {"org": run.org, "namespace": OBS_NS, "name": SOURCE_NAME}
    body = {
        **named,
        "kind": "notion",
        "items": [{"type": "workspace"}],
        "access": "observed",
        "credential": INTEGRATION_TOKEN,
        "kind_options": {CADENCE_OPTION: args.observed_cadence_s},
    }
    op = "knowledge.source.add"
    headers = {**await held.admin.headers(ADMIN_EMAIL), **request_headers(held, "setup", "add")}
    async with client(run, headers) as http:
        r = await http.post(f"/v1/{op}", json=body)
        if r.status_code == 422 and refusal_code(r) == "SOURCE_EXISTS":
            op = "knowledge.source.check"
            r = await http.post(f"/v1/{op}", json=named)
    if not r.is_success:
        return f"{op} answered {refusal(r)}"
    if held.upstream.count("search", INTEGRATION_TOKEN) <= before:
        return "the deployment's requests do not reach the bench upstream"
    return None


async def _source(run: ArmRun, held: Held, cadence_s: int) -> str | None:
    """The source's id, notice version and cadence, and its collection's mirror. A source an
    earlier run kept lists at the cadence it was added at, so one that states another is
    set to `cadence_s` first, by the collection admin, as its own admin would change it."""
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
    found = [
        s
        for s in answer_of(r).get("presentable") or []
        if s.get("name") == SOURCE_NAME and s.get("namespace") == OBS_NS
    ]
    if not found:
        return f"{SOURCE_NAME} is not presentable on {OBS_NS}"
    held.source_id, held.notice_version = str(found[0]["id"]), int(found[0]["notice_version"])
    src = await source_store.latest_source(run.org, OBS_NS, SOURCE_NAME)
    if src is not None and src.kind_options.get(CADENCE_OPTION) != cadence_s:
        if why := await _set_cadence(run, held, cadence_s):
            return why
        src = await source_store.latest_source(run.org, OBS_NS, SOURCE_NAME)
    if src is None:
        return f"{SOURCE_NAME} is not registered on {OBS_NS}"
    held.cadence_s = observed_cadence.cadence_of(src)
    held.mirror = await mirrors.live_mirror(run.org, OBS_NS)
    return None if held.mirror else f"{OBS_NS} has no live mirror"


async def _set_cadence(run: ArmRun, held: Held, cadence_s: int) -> str | None:
    """The source set to list at `cadence_s` by the collection admin; why not, else None."""
    assert held.admin is not None
    body = {
        "org": run.org,
        "namespace": OBS_NS,
        "name": SOURCE_NAME,
        "kind_options": {CADENCE_OPTION: cadence_s},
    }
    headers = {**await held.admin.headers(ADMIN_EMAIL), **request_headers(held, "setup", "cadence")}
    async with client(run, headers) as http:
        r = await http.post("/v1/knowledge.source.update", json=body)
    return None if r.is_success else f"knowledge.source.update answered {refusal(r)}"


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
    gives: it fetches and embeds every item the listings store once."""
    assert held.people is not None
    started = time.monotonic()
    late = {held.people.subject(held.workload.email(p)) for p in held.late}
    params = {"org": run.org, "id": held.source_id}
    while True:
        rows = await read(run.ch, PRESENTERS_SQL, params, "setup", "first-ingest")
        unlisted = [
            r
            for r in rows
            if str(r["person"]) not in late
            and r["state"] == "presenting"
            and int(r["listed_ms"]) <= 0
        ]
        if rows and not unlisted:
            held.first_ingest_s = round(time.monotonic() - started, 1)
            return None
        if time.monotonic() - started > deadline_s:
            return (
                f"the first ingest did not end within {deadline_s:,.0f} s: "
                f"{len(unlisted)} presenters unlisted"
            )
        await asyncio.sleep(POLL_S)


@asynccontextmanager
async def server_stores() -> AsyncIterator[None]:
    """The server's own store clients, connected for the block: the setup's writes in this
    process and the instance registry's read go through them."""
    from server.core import pg
    from server.core.ch import get_client

    server = get_client()
    await server.connect()
    try:
        yield
    finally:
        await server.disconnect()
        if pg.enabled():
            await pg.close_pool()


async def _setup(run: ArmRun, args: argparse.Namespace) -> str | None:
    """The source's arms' setup, once a run, with the mix stopped (module docstring)."""
    held = held_of(run)
    async with server_stores():
        try:
            return await _set_up(run, args, held)
        except PeopleRefused as e:
            return str(e)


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
    if why := await _source(run, held, args.observed_cadence_s):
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
    """The source removed and each presenter's `viewer` on the collection revoked,
    `PEOPLE_CONCURRENCY` at a time (`grants_call`); the collection admin's `admin` kept,
    since the collection's last admin cannot be revoked. Every refused revoke is counted,
    and the first `TEARDOWN_REFUSALS` are named."""
    w = held_of(run).workload
    emails = [w.email(p) for p in range(w.presenters)]
    gate = asyncio.Semaphore(PEOPLE_CONCURRENCY)
    async with client(run, run.admin) as http:
        r = await http.post(
            "/v1/knowledge.source.remove",
            json={"org": run.org, "namespace": OBS_NS, "name": SOURCE_NAME},
        )

        async def revoke(email: str) -> str:
            """'' once revoked, else why not."""
            body = {"org": run.org, "namespace": OBS_NS, "subject": email, "role": "viewer"}
            async with gate:
                try:
                    g = await grants_call(http, "grants.revoke", body)
                except httpx.HTTPError as e:
                    return f"{email}: {type(e).__name__}"
            return "" if g.is_success else f"{email}: {call_outcome(g)}"

        refused = [why for why in await asyncio.gather(*map(revoke, emails)) if why]
    return {
        "source_removed": r.is_success,
        "revoked": len(emails) - len(refused),
        "refused": len(refused),
        "refusals": refused[:TEARDOWN_REFUSALS],
        "kept": [f"{ADMIN_EMAIL} admin on {OBS_NS}"],
    }


OBSERVED: Final = Shared(
    NAME,
    serve,
    _preflight,
    _setup,
    _teardown,
    teardown_wanted=lambda args: bool(args.observed_teardown),
    describe=describe,
)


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
    poll_errors: int = 0  # readable polls that raised or were refused
    now: Callable[[], float] = time.time  # the wall clock T0 and the pass are read on

    @property
    def params(self) -> dict[str, Any]:
        return {"org": self.run.org, "id": self.held.source_id}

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
        """Every presenter but the late present and not stopped before T0, and every
        reader presenting: a reader waiting to be listed is in no listing, so their
        searches would time empty answers."""
        rows = await self.rows("precondition")
        late = self.late_subjects()
        kept = [r for r in rows if str(r["person"]) not in late]
        stopped = sum(r["state"] == "stopped" for r in kept)
        expected = self.held.workload.presenters - len(self.held.late)
        self.result.measured.update(presenters=expected, stopped=stopped)
        if len(kept) - stopped < expected:
            missing = max(0, expected - len(kept))
            return (
                f"presenters stopped by the listing pass: {stopped}; "
                f"presenters seeded short: {missing}"
            )
        states = {str(r["person"]): r["state"] for r in kept}
        waiting = sum(states.get(self.subject(p)) != "presenting" for p in self.held.readers)
        return f"reading presenters waiting to be listed: {waiting}" if waiting else None

    async def wait_t0(self) -> float | None:
        """T0, the start of the first pass to start after the arm does: the first listing
        request under a presenter's credential once no presenter but the late is due a
        listing, so a pass under way when the arm starts, which listed some presenters
        before it, is never timed. A pass under way is waited out for a cadence and a
        pass's interval; the next is due at its first presenter's due time
        (`first_due_ms`) and waited for a pass's interval and `ROUTE_S` past it. None
        when there is no T0 (`no_t0`)."""
        from server.knowledge.app import observed_cadence

        up, late, cadence = self.held.upstream, self.late_subjects(), self.held.cadence_s
        interval = observed_cadence.cadence_floor_s()
        base = up.presenter_requests("search")
        quiet_by = time.monotonic() + min(cadence + interval, self.deadline - time.monotonic())
        while True:
            seen = up.presenter_requests("search")
            now = self.now()
            due = first_due_ms(await self.rows("t0"), late, cadence, int(now * 1000)) / 1000
            if due > now:
                break
            if time.monotonic() + POLL_S > quiet_by:
                self.no_t0(
                    base,
                    f"a presenter was due a listing throughout {cadence + interval:,} s: "
                    "no pass ended within the cadence",
                )
                return None
            await asyncio.sleep(POLL_S)
        start_by = time.monotonic() + min(
            due - now + interval + ROUTE_S, self.deadline - time.monotonic()
        )
        while time.monotonic() < start_by:
            if up.presenter_requests("search") > seen:
                return self.now()
            await asyncio.sleep(ROUTE_POLL_S)
        self.no_t0(base, f"no presenter was listed within {interval + ROUTE_S:,.0f} s of being due")
        return None

    def no_t0(self, base: int, miss: str) -> None:
        """No T0: the row withheld when the bench upstream counted no listing request under
        a presenter's credential past `base`, since only the deployment's pass sends one,
        else missed with `miss`."""
        if self.held.upstream.presenter_requests("search") == base:
            self.result.withheld = (
                "the deployment's listing requests do not reach the bench upstream"
            )
        else:
            self.result.miss(miss)

    async def first_pass(self, t0: float) -> list[Row]:
        """The pass from T0, judged against the cadence, with its listing requests, its
        spend and what it asked of the bench upstream; a pass the upstream may have set
        the time of is unresolved. The presenter rows read as it ended, from which the
        next pass is counted."""
        up = self.held.upstream
        asked = {r: up.presenter_requests(r) for r in ("search", "page", "blocks")}
        busy = up.busy_s()
        up.peak()
        samples: list[tuple[float, int]] = []
        rows: list[Row] = []

        async def done() -> bool:
            rows[:] = await self.rows("pass")
            n = pending(rows, int(t0 * 1000))
            samples.append((self.now(), n))
            return n == 0

        await self.until(done, POLL_S)
        ended = samples[-1][0]
        pass_s = pass_seconds(samples, t0)
        cadence = self.held.cadence_s
        span = max(ended - t0, 1.0)
        listed = {r: up.presenter_requests(r) - n for r, n in asked.items()}
        share = round((up.busy_s() - busy) / span, 3)
        self.result.measured.update(
            cadence_s=cadence,
            pass_s=pass_s,
            pending_by_minute=[n for _t, n in samples],
            listing_requests=listed,
            spend_usd=await self.pass_spend(t0, ended),
            upstream={
                "pages_per_s": round(listed["search"] / span, 1),
                "busy_share": share,
                "in_flight_peak": up.peak(),
            },
        )
        if share > UPSTREAM_BUSY_MAX:
            self.result.unresolved.append(
                f"the bench upstream spent {share:.0%} of the pass rendering listing pages: "
                "it, not the server, may set the pass time"
            )
        if pass_s is None:
            self.result.miss(
                f"the pass from T0 did not end within the window (cadence {cadence} s)"
            )
        elif pass_s > cadence:
            self.result.miss(f"pass {pass_s} s > cadence {cadence} s")
        return rows

    async def pass_spend(self, started: float, ended: float) -> float:
        """What the source's listing turns booked to the mirror's private ledger from
        `started` until `SPEND_BOOKED_S` past `ended`, read once that time has passed, or
        at the window's end: a turn books its spend as it ends, so one running at `ended`
        has booked it by then."""
        until = ended + SPEND_BOOKED_S
        await asyncio.sleep(max(min(until - self.now(), self.deadline - time.monotonic()), 0.0))
        params = {
            **self.params,
            "mirror": self.held.mirror,
            "op": LISTING_OP,
            "s": int(started * 1000),
            "u": int(until * 1000),
        }
        spend = await read(self.run.ch, SPEND_SQL, params, NAME, "spend")
        return round(float(spend[0]["usd"] or 0) if spend else 0.0, 4)

    async def next_pass(self, step: str, since: Sequence[Row] | None = None) -> int | None:
        """Wait until every presenting person but the late has listed again since the
        presenter rows `since`, or since now: when the last of those listings started
        (milliseconds since the epoch), or None when the window ends first."""
        snapshot = complete_passes(
            await self.rows(step) if since is None else since, self.late_subjects()
        )
        last: list[int] = []

        async def done() -> bool:
            rows = await self.rows(step)
            if not passed(snapshot, rows):
                return False
            listed = (int(r["listed_ms"]) for r in rows if str(r["person"]) in snapshot)
            last.append(max(listed, default=0))
            return True

        return last[0] if await self.until(done, POLL_S) else None

    async def turn_ended(self, after_ms: int) -> int | None:
        """When the source's first turn that ended past `after_ms` ended (milliseconds),
        read every `POLL_S` up to the window's end: a turn's record is written once its
        copies are."""
        params = {**self.params, "ns": OBS_NS, "after": after_ms}
        ended: list[int] = []

        async def recorded() -> bool:
            ended.extend(
                int(r["ended_ms"])
                for r in await read(self.run.ch, TURN_ENDED_SQL, params, NAME, "turn")
            )
            return bool(ended)

        return ended[0] if await self.until(recorded, POLL_S) else None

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
        expected = w.stored_sets(presenting(w))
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
        the first search of theirs that returns an item of their listing. A poll that
        raises or is refused counts in `poll_errors` and is read again."""
        w = self.held.workload
        rng = random.Random(f"{w.seed}:readable")

        async def one(k: int, p: int) -> None:
            await asyncio.sleep(k * LATE_EVERY_S)
            email = w.email(p)
            item = rng.choice(w.listing(p))
            readable[email] = None
            sent = time.monotonic()
            try:
                r = await present(self.run, self.held, p, True, "late")
            except (httpx.HTTPError, PeopleRefused) as e:
                self.result.miss(f"the present of {email} raised {type(e).__name__}")
                return
            if not r.is_success:
                self.result.miss(f"the present of {email} answered {refusal(r)}")
                return
            query = item_query(w.seed, item)

            async def found() -> bool:
                try:
                    headers = await self.held.headers(p, NAME, "readable")
                    async with client(self.run, headers) as http:
                        got = await http.post("/v1/search.query", json=obs_search(self.run, query))
                except (httpx.HTTPError, PeopleRefused):
                    got = None
                if got is None or not got.is_success:
                    self.poll_errors += 1
                    return False
                return item in hit_items(answer_of(got))

            if await self.until(found, READABLE_POLL_S):
                readable[email] = round(time.monotonic() - sent, 1)

        await asyncio.gather(*(one(k, p) for k, p in enumerate(self.held.late)))

    async def check_rewrites(self, started: float, last_listed_ms: int) -> None:
        """The copy versions the mirror wrote over the changed pass, from `started` until
        the end of the turn that ran the pass's last listing, against the items whose
        presenter set the changes moved: a rewrite of a copy whose set did not change
        fails, and so does a second rewrite of one while its versions are unmerged
        (`REWRITTEN_SQL`). The late presenters present over the same pass, and each turn
        that lists one of them changes the sets of their items, so those items' versions
        are counted apart and not judged."""
        w = self.held.upstream.workload  # the changed one
        ended_ms = await self.turn_ended(last_listed_ms)
        if ended_ms is None:
            self.result.unresolved.append(
                "the changed pass's last turn recorded no end within the window: "
                "its rewrites are unread"
            )
            return
        window = {
            "org": self.run.org,
            "mirror": self.held.mirror,
            "s": int(started * 1_000_000_000),
            "u": ended_ms * 1_000_000,
        }
        written = await read(self.run.ch, REWRITTEN_SQL, window, NAME, "rewrites")
        rows = await read(self.run.ch, CHUNK_ROWS_SQL, window, NAME, "rewrites")
        late = {i for p in self.held.late for i in w.listing(p)}
        changed = w.items_changed - late
        counts = rewrite_counts(written, changed, late)
        documents = counts["changed"] + counts["other"]
        # Under the Postgres authority a copy's ClickHouse row can be published after the
        # turn that wrote it, so the count can trail the pass: reported, not judged.
        judged = not pg_authority()
        self.result.measured["rewrites"] = {
            "documents": documents,
            "late_documents": counts["late"],
            "chunks": int(rows[0]["chunks"]) if rows else 0,
            "chunk_ivf": int(rows[0]["chunk_ivf"]) if rows else 0,
            "per_change": round(counts["changed"] / CHANGED, 1),
            "changed_items": len(changed),
            "late_items": len(late),
            "judged": judged,
        }
        if judged and documents > len(changed):
            self.result.miss(f"list rewrites {documents} > {len(changed)} items whose set changed")

    async def mirror_reads(self) -> None:
        """The reading presenters' searches, round robin, at the mix's permission-filtered
        search rate, until the steps end. A call that raises, a session renewal among
        them, or is refused other than by a 429 counts as an error."""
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
            try:
                headers = await self.held.headers(p, NAME, "reads")
                t = time.perf_counter()
                async with client(self.run, headers) as http:
                    r: httpx.Response | None = await http.post(
                        "/v1/search.query", json=obs_search(self.run, queries[i])
                    )
            except (httpx.HTTPError, PeopleRefused):
                r = None
            self.reads.calls += 1
            if r is None or not r.is_success:
                self.reads.errors += r is None or is_error(call_outcome(r))
                return
            self.reads.ms.append((time.perf_counter() - t) * 1000)
            self.reads.leaks += leaked(w, p, answer_of(r))

        await open_loop_at(times, 64, send, span_s=span, stop=self.done)

    async def steps(self) -> None:
        held, result = self.held, self.result
        late: asyncio.Task[None] | None = None
        try:
            if (t0 := await self.wait_t0()) is None:
                return
            ended = await self.first_pass(t0)
            if await self.next_pass("second-pass", ended) is None:
                result.miss("the second pass did not end within the window")
                return
            await self.check_latest()
            await self.check_access_sets()
            held.upstream.workload = held.workload.changed()
            changed_from = self.now()
            readable: dict[str, float | None] = {}
            late = asyncio.create_task(self.late_presents(readable))
            last_listed = await self.next_pass("changed-pass")
            if last_listed is None:
                result.miss("the pass after the changes did not end within the window")
            else:
                await self.check_rewrites(changed_from, last_listed)
            await late
            figures, misses = readable_misses(readable)
            result.measured["readable_s"] = {**figures, "poll_errors": self.poll_errors}
            for m in misses:
                result.miss(m)
        finally:
            self.done.set()
            # A step that raised leaves the late presenters polling until the window's end.
            if late is not None and not late.done():
                late.cancel()
                with suppress(asyncio.CancelledError):
                    await late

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


async def server_versions() -> list[Row] | str:
    """Each build the deployment's live servers run, with its schema version and how many
    run it, from the instance registry: a mixed fleet shows as more than one; why it was
    not read, as text."""
    from server.core import instances
    from server.core.ch import get_client

    try:
        async with server_stores():
            live = await instances.read_live(get_client(), cache=False)
    except Exception as e:  # noqa: BLE001 — an unread registry leaves the row without versions
        return f"the instance registry was not read: {type(e).__name__}"
    builds = Counter(
        (str(r.get("build_commit") or ""), int(r.get("schema_version") or 0)) for r in live
    )
    return [
        {"build": build, "schema_version": schema, "servers": n}
        for (build, schema), n in sorted(builds.items())
    ]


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
        stored_items=w.stored_items(presenting(w)),
        reads=obs.reads.figures(),
        first_ingest_s=held.first_ingest_s,
        reused=held.reused,
        server_versions=await server_versions(),
    )
    if not result.withheld:
        for m in obs.reads.misses():
            result.miss(m)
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
    paired: Paired, listed: Callable[[int, int], bool], readers: Sequence[int]
) -> tuple[dict[str, Any], list[str]]:
    """The recheck arm's figures and misses from its pairs (`documents_scale_arms.Paired`).
    Each side's calls are judged as the load mix judges an entry's (`call_misses`). A pair
    is judged when its rechecked call rechecked its top hits (`rechecked`); the others
    are counted in `recheck_unavailable`."""
    misses = [
        *call_misses(
            "rechecked searches",
            paired.calls,
            sum(a.ok for _i, a, _b in paired.sent),
            paired.errors_a,
        ),
        *call_misses(
            "plain searches",
            paired.calls,
            sum(b.ok for _i, _a, b in paired.sent),
            paired.errors_b,
        ),
    ]
    clamps = dropped = unavailable = 0
    for i, a, b in paired.sent:
        if not (a.ok and b.ok):
            continue
        answer = answer_of(a.response)
        clamps += clamped(answer)
        if not rechecked(answer):
            unavailable += 1
            continue
        kept, top = hit_items(answer), hit_items(answer_of(b.response))[:RECHECK_ITEMS]
        p = readers[i % len(readers)]
        dropped += sum(1 for item in top if listed(p, item) and item not in kept)
    if clamps:
        misses.append(f"recheck_permissions clamped below {RECHECK_ITEMS} on {clamps} calls")
    if paired.judged and paired.delta_ms > RECHECK_ADDED_P95_MS:
        misses.append(f"recheck adds {paired.delta_ms} ms at p95 > {RECHECK_ADDED_P95_MS} ms")
    if dropped:
        misses.append(f"recheck dropped an admitted item: {dropped}")
    figures = {
        "pairs": paired.calls,
        "judged": paired.judged,
        "recheck_unavailable": unavailable,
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
    `recheck_permissions: 10` and with 0, the same query in each pair. A side whose calls
    failed fails it (`judge_recheck`); with no other miss and no pair whose top hits the
    build rechecked, the arm is withheld, with the page reads the bench upstream served
    under the readers' credentials over the window, which a recheck of their hits would
    send."""
    held = _ready(run)
    if isinstance(held, str):
        return withheld_row(held)
    w = held.workload
    readers = list(held.readers)
    rng = random.Random(f"{w.seed}:recheck")
    queries = [ds.query_text(rng) for _ in range(PAIRS)]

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
        return rechecked(answer_of(a.response))

    async def pairs() -> Paired:
        return await paired_delta(
            sender(RECHECK_ITEMS), sender(0), pairs=PAIRS, rate=PAIR_RATE, judged=judged
        )

    def page_reads() -> int:
        return sum(held.upstream.count("page", w.credential(p)) for p in readers)

    before = page_reads()
    window, paired = await run.mix_window("recheck", 2 * PAIRS / PAIR_RATE, pairs)
    result = ArmResult()
    figures, misses = judge_recheck(paired, w.lists, readers)
    result.measured.update(figures, reader_page_reads=page_reads() - before)
    for m in misses:
        result.miss(m)
    if not paired.judged and not misses:
        result.withheld = (
            "the build rechecks no observed copy: every hit is recheck_unavailable"
            if figures["recheck_unavailable"]
            else "no pair was answered with a hit to recheck"
        )
        return result.row()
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
        help="items of the observed source: the deployment's item count of the kind",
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
        help="the source's listing cadence, set on a source an earlier run kept too: at "
        "least the option's lower bound and a sync interval, at most half "
        "knowledge_source_acl_stale_seconds",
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
    "item_title",
    "rewrite_counts",
]
