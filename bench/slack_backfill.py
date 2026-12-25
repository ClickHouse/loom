"""How long a Slack source's first 365 days take to read, against a stub that enforces
Slack's method tiers and answers a rate limit with Retry-After, on a virtual clock, so a
backfill of months is computed in minutes and calls no provider.

Every request goes through the real client (`server.clients.slack`), the real draw
(`server.clients.upstream_draw`) and the real budget (`server.core.upstream_budget`
deciding with `server.core.gcra`), whose state is held in memory on the virtual clock.
The turn around them follows the sync's plan (`server.knowledge.app.source_sync_slack`),
with its own constants: each pass gives the turn SLACK_TURN_SHARE of its start window;
leg 1 lists each channel's last two days until RECENT_SHARE_LEFT of the share is left;
the reply re-reads take up to RECHECK_PER_TURN stored threads at the rounds' quotas until
WALK_SHARE_LEFT is left; the walks list each channel's history down to the read floor, a
page of 999 messages a call and HISTORY_PAGES_PER_CHANNEL pages a listing, reading each
new thread's replies and each member's name the process does not hold. A 429 or a
refusal the scope cannot wait out ends the turn, as `_legs` does. Nothing is written: a
written item costs `--write-s` of the turn. The next pass starts
knowledge_source_sync_interval_seconds after the turn ends.

    PYTHONPATH=$PWD .venv/bin/python -m bench.slack_backfill --out bench/results/slack_backfill.json
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import functools
import json
import math
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from server.clients import slack, upstream_draw
from server.core import gcra, upstream_budget
from server.knowledge.app import source_draw
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_slack as turn_plan
from server.knowledge.domain import slack as slack_domain
from server.settings import settings

DAY_S = 86400
TOKEN = "xoxb-0000000000-bench-backfill-token"
TEAM = "TBENCH0001"
ORG = "bench-slack-backfill"
# Slack's per-minute limits by method, which the stub enforces: Tier 2, 3 and 4, and
# auth.test's own generous tier.
TIER_PER_MINUTE = {
    "auth.test": 600,
    "conversations.history": 50,
    "conversations.replies": 50,
    "conversations.info": 50,
    "users.conversations": 50,
    "users.info": 100,
}
WINDOW_S = 60.0
START = datetime(2026, 1, 1, tzinfo=UTC).timestamp()  # the virtual clock's first instant
MAX_VIRTUAL_DAYS = 400  # a run that has not finished by then reports how far it got
SCENARIOS: dict[str, dict[str, Any]] = {
    # A busy workspace: 20 channels, 200 top-level messages a channel-day, 15% of them
    # starting a thread of 6 replies on average, among 500 members.
    "busy": {"channels": 20, "messages": 200, "thread_share": 0.15, "replies": 6, "members": 500},
    # A small team's workspace.
    "small": {"channels": 5, "messages": 40, "thread_share": 0.2, "replies": 4, "members": 60},
    # The busy one, with another client of the same app taking 10 history and 10
    # replies calls a minute, so Loom's documented pace meets 429s and Retry-After.
    "busy-shared": {
        "channels": 20,
        "messages": 200,
        "thread_share": 0.15,
        "replies": 6,
        "members": 500,
        "foreign_per_minute": 10,
    },
}


class Clock:
    """The virtual clock: epoch seconds, moved by the stub's latency and by every wait."""

    def __init__(self) -> None:
        self.now = START

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


class MemoryBudgets:
    """The budget store in memory, on the virtual clock, with the stores' compare-and-set
    and their JSON round trip."""

    name = "memory"

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.rows: dict[upstream_budget.BudgetKey, tuple[int, dict[str, Any]]] = {}

    async def read(self, key: upstream_budget.BudgetKey) -> tuple[gcra.State, float]:
        if key not in self.rows:
            return gcra.EMPTY, self.clock.now
        token, body = self.rows[key]
        return gcra.from_json(token, body), self.clock.now

    async def write(
        self, key: upstream_budget.BudgetKey, read: gcra.State, new: gcra.State, *, durable: bool
    ) -> bool:
        token = self.rows[key][0] if key in self.rows else 0
        if token != read.fencing_token:
            return False
        self.rows[key] = (token + 1, json.loads(json.dumps(gcra.to_json(new))))
        return True

    async def scan(self, org: str, keys: Any) -> list[Any]:
        return []


@dataclass
class Shape:
    channels: int
    messages: int
    thread_share: float
    replies: int
    members: int
    days: int = 365
    foreign_per_minute: int = 0
    latency_s: float = 0.25
    write_s: float = 0.0
    # A change to weigh, not the sync's behaviour: while a first walk is in progress, the
    # older reply round takes only its floor (RECHECK_OLD_MIN) and the walk the rest.
    walk_first: bool = False

    def channel_ids(self) -> list[str]:
        return [f"CBENCH{i:04d}" for i in range(self.channels)]


def _mix(*parts: int) -> int:
    """A cheap deterministic hash of small integers."""
    h = 0x9E3779B97F4A7C15
    for p in parts:
        h ^= p + 0x9E3779B97F4A7C15 + ((h << 6) & 0xFFFFFFFFFFFFFFFF) + (h >> 2)
        h &= 0xFFFFFFFFFFFFFFFF
    return h


def ts_text(at: float) -> str:
    return f"{int(at)}.{round((at - int(at)) * 1e6):06d}"


def ts_float(text: str) -> float:
    return float(text) if text else 0.0


class Workspace:
    """The stub's workspace: every channel-day's messages, made from the shape, so a day
    after the start is posted as the virtual clock reaches it. Authors follow a Zipf law
    over the members, as a few members post most messages."""

    def __init__(self, shape: Shape) -> None:
        self.shape = shape
        weights = [1 / (r + 1) ** 1.1 for r in range(shape.members)]
        total, acc = sum(weights), 0.0
        self.cdf = []
        for w in weights:
            acc += w / total
            self.cdf.append(acc)
        self.channel_no = {c: i for i, c in enumerate(shape.channel_ids())}
        self._days: OrderedDict[tuple[int, int], list[tuple[float, int]]] = OrderedDict()

    def member(self, *parts: int) -> str:
        u = (_mix(*parts) % 1_000_000) / 1_000_000
        return f"UBENCH{min(bisect.bisect_left(self.cdf, u), self.shape.members - 1):05d}"

    def day(self, ch: int, day: int) -> list[tuple[float, int]]:
        """A channel-day's top-level messages, newest first: (time, index)."""
        key = (ch, day)
        found = self._days.get(key)
        if found is None:
            n, step = self.shape.messages, DAY_S / self.shape.messages
            found = [(day * DAY_S + (i + 0.5) * step, i) for i in reversed(range(n))]
            self._days[key] = found
            if len(self._days) > 4096:
                self._days.popitem(last=False)
        return found

    def replies_of(self, ch: int, day: int, i: int) -> int:
        """A thread parent's reply count, 0 for a message that starts none."""
        h = _mix(ch, day, i)
        if (h % 10_000) / 10_000 >= self.shape.thread_share:
            return 0
        return 1 + (h >> 20) % (2 * self.shape.replies - 1)

    @functools.lru_cache(maxsize=200_000)  # noqa: B019 — one workspace a run, dropped with it
    def message(self, ch: int, at: float, i: int) -> dict[str, Any]:
        """One top-level message; the stub and the client only read it."""
        day = int(at // DAY_S)
        ts = ts_text(at)
        m: dict[str, Any] = {"type": "message", "ts": ts, "user": self.member(ch, day, i, 0)}
        n = self.replies_of(ch, day, i)
        if n:
            m |= {
                "thread_ts": ts,
                "reply_count": n,
                "latest_reply": ts_text(at + n * 60),
                "reply_users": sorted({self.member(ch, day, i, j + 1) for j in range(n)}),
            }
        return m

    def thread(self, ch: int, ts: str) -> list[dict[str, Any]]:
        at = ts_float(ts)
        day = int(at // DAY_S)
        i = round((at - day * DAY_S) / (DAY_S / self.shape.messages) - 0.5)
        parent = self.message(ch, at, i)
        out = [parent]
        for j in range(int(parent.get("reply_count") or 0)):
            rt = ts_text(at + (j + 1) * 60)
            out.append({"ts": rt, "thread_ts": ts, "user": self.member(ch, day, i, j + 1)})
        return out


@dataclass
class Stub:
    """Slack's API as the client sees it: each method's limit over a sliding minute, the
    calls another client of the app takes from it, and a 429 with Retry-After past it."""

    clock: Clock
    ws: Workspace
    calls: Counter[str] = field(default_factory=Counter)
    throttled: Counter[str] = field(default_factory=Counter)
    windows: dict[str, list[float]] = field(default_factory=dict)
    foreign_next: dict[str, float] = field(default_factory=dict)

    def _foreign(self, method: str, window: list[float]) -> None:
        """Another client's calls, evenly spaced, taken whether or not the limit is met."""
        rate = self.ws.shape.foreign_per_minute
        if not rate or method not in ("conversations.history", "conversations.replies"):
            return
        nxt = self.foreign_next.setdefault(method, START)
        while nxt <= self.clock.now:
            window.append(nxt)
            nxt += WINDOW_S / rate
        self.foreign_next[method] = nxt

    def admit(self, method: str) -> float | None:
        """None to answer, else the Retry-After of a 429."""
        window = self.windows.setdefault(method, [])
        self._foreign(method, window)
        now = self.clock.now
        cut = bisect.bisect_right(window, now - WINDOW_S)
        del window[:cut]
        window.sort()
        if len(window) >= TIER_PER_MINUTE[method]:
            return max(1.0, math.ceil(window[0] + WINDOW_S - now))
        window.append(now)
        return None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        await asyncio.sleep(0)
        self.clock.now += self.ws.shape.latency_s
        self.calls[method] += 1
        wait = self.admit(method)
        if wait is not None:
            self.throttled[method] += 1
            return httpx.Response(429, headers={"retry-after": str(int(wait))}, json={})
        params = dict(request.url.params)
        headers = {}
        if method == "auth.test":
            headers["x-oauth-scopes"] = "channels:history,channels:read,users:read"
            body: dict[str, Any] = {
                "team_id": TEAM,
                "url": "https://bench.slack.com/",
                "user": "loom",
                "bot_id": "BBENCH0001",
            }
        elif method == "users.conversations":
            body = {
                "channels": [
                    {"id": c, "name": c.lower(), "is_member": True}
                    for c in self.ws.shape.channel_ids()
                ],
                "response_metadata": {"next_cursor": ""},
            }
        elif method == "users.info":
            body = {"user": {"id": params["user"], "real_name": params["user"].lower()}}
        elif method == "conversations.history":
            body = self.history(params)
        elif method == "conversations.replies":
            body = self.replies(params)
        else:
            return httpx.Response(404, json={})
        return httpx.Response(200, headers=headers, json={"ok": True, **body})

    def history(self, p: dict[str, str]) -> dict[str, Any]:
        ch = self.ws.channel_no[p["channel"]]
        oldest = ts_float(p.get("oldest", ""))
        top = min(ts_float(p["latest"]) if p.get("latest") else math.inf, self.clock.now)
        if p.get("cursor"):
            top = min(top, ts_float(p["cursor"][1:]))
        limit, out = int(p.get("limit") or 100), []
        day = int(math.floor(min(top, self.clock.now) / DAY_S))
        while len(out) <= limit and day * DAY_S + DAY_S > oldest:
            for at, i in self.ws.day(ch, day):
                if oldest < at < top:
                    out.append(self.ws.message(ch, at, i))
                    if len(out) > limit:
                        break
            day -= 1
        more = len(out) > limit
        page = out[:limit]
        cursor = "c" + page[-1]["ts"] if more else ""
        return {"messages": page, "has_more": more, "response_metadata": {"next_cursor": cursor}}

    def replies(self, p: dict[str, str]) -> dict[str, Any]:
        ch = self.ws.channel_no[p["channel"]]
        found = self.ws.thread(ch, p["ts"])
        start = int(p["cursor"][1:]) if p.get("cursor") else 0
        limit = int(p.get("limit") or 1000)
        page = found[start : start + limit]
        nxt = f"r{start + limit}" if start + limit < len(found) else ""
        return {"messages": page, "response_metadata": {"next_cursor": nxt}}


class Ended(Exception):
    """The turn's share is spent."""


@dataclass
class Walk:
    before: float  # the walk's position: it lists below this
    done: bool = False
    finished_at: float = 0.0


@dataclass
class Round:
    started: float = 0.0
    done: int = 0


@dataclass
class Sim:
    """What the source's sync state and the process's caches hold between turns."""

    shape: Shape
    clock: Clock
    stub: Stub
    floor: float
    walks: dict[str, Walk]
    threads: set[str] = field(default_factory=set)  # stored threads with replies
    # The stored threads by their last reply: those within RECENT_S, oldest first, then
    # the older ones, in the order they were stored.
    recent: deque[tuple[float, str]] = field(default_factory=deque)
    older: list[str] = field(default_factory=list)
    seen_days: set[tuple[str, int]] = field(default_factory=set)
    names: dict[str, float] = field(default_factory=dict)  # member -> cached until
    walk_cursor: int = 0
    rounds: dict[str, Round] = field(default_factory=lambda: {"recent": Round(), "older": Round()})
    by_leg: Counter[str] = field(default_factory=Counter)
    leg_s: Counter[str] = field(default_factory=Counter)
    turns: Counter[str] = field(default_factory=Counter)
    walk_turn_s: list[float] = field(default_factory=list)

    async def names_of(self, members: set[str]) -> None:
        """The members' names: the process's cache (USER_CACHE_MAX, USER_CACHE_TTL_S),
        else one users.info each."""
        for m in sorted(members):
            if self.names.get(m, 0.0) > self.clock.now:
                continue
            await slack.user_info(TOKEN, m)
            if len(self.names) >= turn_plan.USER_CACHE_MAX:
                self.names.pop(next(iter(self.names)))
            self.names[m] = self.clock.now + turn_plan.USER_CACHE_TTL_S

    async def fetch_thread(self, cid: str, ts: str) -> None:
        """A thread's replies, every page, its members' names, and its write."""
        found: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page = await slack.replies(TOKEN, cid, ts, cursor=cursor)
            found += page.messages
            cursor = page.next_cursor
            if not cursor:
                break
        await self.names_of({str(m.get("user") or "") for m in found} - {""})
        key = f"{cid}/{ts}"
        if key not in self.threads:
            self.threads.add(key)
            last = max(ts_float(str(m["ts"])) for m in found)
            if last >= self.clock.now - turn_plan.RECENT_S:
                self.recent.append((last, key))
            else:
                self.older.append(key)
        self.clock.now += self.shape.write_s

    async def take(self, cid: str, m: dict[str, Any], day_authors: dict[int, set[str]]) -> None:
        ts = str(m["ts"])
        if m.get("thread_ts") == ts:
            if f"{cid}/{ts}" not in self.threads:
                await self.fetch_thread(cid, ts)
        else:
            day_authors.setdefault(int(ts_float(ts) // DAY_S), set()).add(str(m["user"]))

    async def write_days(self, cid: str, day_authors: dict[int, set[str]]) -> None:
        """Each completed channel-day's write: its authors' names, once a day is new."""
        for day, authors in sorted(day_authors.items(), reverse=True):
            if (cid, day) in self.seen_days:
                continue
            await self.names_of(authors)
            self.seen_days.add((cid, day))
            self.clock.now += self.shape.write_s
        day_authors.clear()


def _spent(sim: Sim, stop: float) -> None:
    if sim.clock.now >= stop:
        raise Ended


async def leg_one(sim: Sim, stop: float) -> None:
    """Each channel's last two days and today, every page."""
    lo = math.floor((sim.clock.now - slack_domain.RELIST_S) / DAY_S) * DAY_S
    for cid in sim.shape.channel_ids():
        _spent(sim, stop)
        cursor, days = "", {}
        while True:
            page = await slack.history(TOKEN, cid, oldest=ts_text(lo), cursor=cursor)
            for m in page.messages:
                _spent(sim, stop)
                await sim.take(cid, m, days)
            cursor = page.next_cursor
            if not cursor:
                break
        await sim.write_days(cid, days)


def _quota(sim: Sim, r: Round, rest: int, target_s: float, least: int, gap: float) -> int:
    """`source_sync_slack._quota`: what is left of the round over the turns left before
    its target."""
    remaining = target_s - (sim.clock.now - (r.started or sim.clock.now))
    return min(rest, max(least, math.ceil(rest * gap / max(remaining, gap))))


async def recheck(sim: Sim, stop: float, gap: float) -> None:
    """The reply re-reads: the older round's floor, the recent round, then the rest of the
    older round's quota, RECHECK_PER_TURN at most."""
    cut = sim.clock.now - turn_plan.RECENT_S
    while sim.recent and sim.recent[0][0] < cut:
        sim.older.append(sim.recent.popleft()[1])
    queues = {"recent": [k for _, k in sim.recent], "older": sim.older}
    want = {}
    for key, target, least in (
        ("recent", turn_plan.RECHECK_ROUND_S, 0),
        ("older", turn_plan.RECHECK_OLD_ROUND_S, turn_plan.RECHECK_OLD_MIN),
    ):
        r = sim.rounds[key]
        rest = max(0, len(queues[key]) - r.done)
        want[key] = _quota(sim, r, rest, target, least, gap)
    if sim.shape.walk_first and not all(w.done for w in sim.walks.values()):
        want["older"] = min(want["older"], turn_plan.RECHECK_OLD_MIN)
    floor_older = min(want["older"], turn_plan.RECHECK_OLD_MIN)
    take_recent = min(want["recent"], turn_plan.RECHECK_PER_TURN - floor_older)
    done = await _round(sim, queues["older"], "older", floor_older, stop)
    await _round(sim, queues["recent"], "recent", take_recent, stop)
    left = min(want["older"], turn_plan.RECHECK_PER_TURN - take_recent) - done
    await _round(sim, queues["older"], "older", left, stop)


async def _round(sim: Sim, queue: list[str], key: str, n: int, stop: float) -> int:
    r = sim.rounds[key]
    if not queue:
        sim.rounds[key] = Round()
        return 0
    if not r.started:
        r.started = sim.clock.now
    done = 0
    for item in queue[r.done : r.done + max(n, 0)]:
        if sim.clock.now >= stop:
            break
        cid, ts = item.split("/", 1)
        await sim.fetch_thread(cid, ts)
        r.done += 1
        done += 1
    if r.done >= len(queue):
        sim.rounds[key] = Round()
    return done


async def walks(sim: Sim, stop: float) -> None:
    """The walks from the walk cursor, each down to the read floor, with what is left of
    the share; a cut walk resumes below the last day it completed."""
    ids = sim.shape.channel_ids()
    order = ids[sim.walk_cursor :] + ids[: sim.walk_cursor]
    for cid in order:
        w = sim.walks[cid]
        if w.done:
            continue
        _spent(sim, stop)
        nxt = (ids.index(cid) + 1) % len(ids)
        try:
            await walk(sim, cid, w, stop)
        except Ended:
            sim.walk_cursor = nxt  # a cut walk hands the next turn's first place on
            raise
        sim.walk_cursor = nxt


async def walk(sim: Sim, cid: str, w: Walk, stop: float) -> None:
    while w.before > sim.floor:
        cursor, days, committed = "", {}, 0.0
        newest_open = math.floor((w.before - 1e-6) / DAY_S)
        try:
            for _ in range(turn_plan.HISTORY_PAGES_PER_CHANNEL):
                _spent(sim, stop)
                page = await slack.history(
                    TOKEN, cid, oldest=ts_text(sim.floor), latest=ts_text(w.before), cursor=cursor
                )
                for m in page.messages:
                    day = int(ts_float(str(m["ts"])) // DAY_S)
                    if day < newest_open:
                        await sim.write_days(cid, days)
                        committed, newest_open = (day + 1) * DAY_S, day
                    _spent(sim, stop)
                    await sim.take(cid, m, days)
                cursor = page.next_cursor
                if not cursor:
                    await sim.write_days(cid, days)
                    w.before, w.done, w.finished_at = sim.floor, True, sim.clock.now
                    return
        except Ended:
            if committed:
                w.before = committed
            raise
        w.before = committed or (newest_open * DAY_S)  # the page bound: on below its days
    w.done, w.finished_at = True, sim.clock.now


async def one_turn(sim: Sim, pass_start: float, gap: float) -> str:
    """One pass's turn: 'done', 'rate_limited' or 'share'."""
    share = turn_plan.SLACK_TURN_SHARE * _pass_seconds()
    start = sim.clock.now
    stops = {
        "leg1": start + share * (1 - turn_plan.RECENT_SHARE_LEFT),
        "recheck": start + share * (1 - turn_plan.WALK_SHARE_LEFT),
        "walk": start + share,
    }
    deadline = pass_start + float(settings.knowledge_source_sync_max_pass_seconds)
    with upstream_draw.scope(
        ORG,
        "sync",
        credential_id="source:bench",
        upstream="slack",
        principal="sync",
        deadline=deadline,
        max_wait_s=source_draw.SYNC_MAX_WAIT_S,
    ):
        leg = "probe"
        try:
            before = sim.stub.calls.copy()
            await slack.auth_test(TOKEN)
            await slack.app_channels(TOKEN)
            after = sim.stub.calls.copy()
            sim.by_leg.update({f"probe:{k}": v for k, v in (after - before).items()})
            before = after
            steps = (
                ("leg1", lambda: leg_one(sim, stops["leg1"])),
                ("recheck", lambda: recheck(sim, stops["recheck"], gap)),
                ("walk", lambda: walks(sim, stops["walk"])),
            )
            for leg, run in steps:
                t0 = sim.clock.now
                try:
                    await run()
                except Ended:
                    pass
                finally:
                    sim.leg_s[leg] += sim.clock.now - t0
                    after = sim.stub.calls.copy()
                    sim.by_leg.update({f"{leg}:{k}": v for k, v in (after - before).items()})
                    before = after
                if leg == "walk":
                    sim.walk_turn_s.append(sim.clock.now - t0)
            return "done" if sim.clock.now < stops["walk"] else "share"
        except slack.Throttled:
            sim.by_leg[f"{leg}:ended_429"] += 1
            return "rate_limited"


def _pass_seconds() -> float:
    return float(settings.knowledge_source_sync_max_pass_seconds) * sync._BUDGET_FRACTION


async def simulate(name: str, shape: Shape) -> dict[str, Any]:
    clock = Clock()
    ws = Workspace(shape)
    stub = Stub(clock, ws)
    store = MemoryBudgets(clock)
    client = httpx.AsyncClient(transport=httpx.MockTransport(stub.handle))
    saved = (upstream_draw._sleep, upstream_draw._monotonic, upstream_budget._store)
    saved_client = slack.get_client
    upstream_draw._sleep, upstream_draw._monotonic = clock.sleep, clock.monotonic
    upstream_budget._store = lambda: store
    slack.get_client = lambda: client
    floor = math.floor(START / DAY_S - shape.days) * DAY_S
    today = math.floor(START / DAY_S) * DAY_S
    sim = Sim(shape, clock, stub, floor, {c: Walk(before=today) for c in shape.channel_ids()})
    interval = float(settings.knowledge_source_sync_interval_seconds)
    wall = time.monotonic()
    try:
        gap = interval
        last_start = None
        while not all(w.done for w in sim.walks.values()):
            if clock.now - START > MAX_VIRTUAL_DAYS * DAY_S:
                break
            pass_start = clock.now
            if last_start is not None:
                gap = min(max(pass_start - last_start, interval), turn_plan.RECHECK_ROUND_S)
            last_start = pass_start
            sim.turns[await one_turn(sim, pass_start, gap)] += 1
            clock.now += interval
    finally:
        upstream_draw._sleep, upstream_draw._monotonic, upstream_budget._store = saved
        slack.get_client = saved_client
        await client.aclose()
    return report(name, shape, sim, time.monotonic() - wall)


def report(name: str, shape: Shape, sim: Sim, wall_s: float) -> dict[str, Any]:
    finished = [w.finished_at for w in sim.walks.values() if w.done]
    left = [w.before for w in sim.walks.values() if not w.done]
    walk_calls = {k.split(":", 1)[1]: v for k, v in sim.by_leg.items() if k.startswith("walk:")}
    pace_s = sum(
        n * WINDOW_S / TIER_PER_MINUTE[m] for m, n in walk_calls.items() if m in TIER_PER_MINUTE
    )
    return {
        "scenario": name,
        "shape": vars(shape),
        "done": len(finished) == shape.channels,
        "days_to_finish": round((max(finished) - START) / DAY_S, 2)
        if len(finished) == shape.channels
        else None,
        "channels_finished": len(finished),
        "days_left_unwalked": round(sum((b - sim.floor) / DAY_S for b in left), 1),
        "virtual_days": round((sim.clock.now - START) / DAY_S, 2),
        "turns": dict(sim.turns),
        "turn_share_s": turn_plan.SLACK_TURN_SHARE * _pass_seconds(),
        "pass_interval_s": float(settings.knowledge_source_sync_interval_seconds),
        "calls": dict(sim.stub.calls),
        "throttled_429": dict(sim.stub.throttled),
        "calls_by_leg": dict(sorted(sim.by_leg.items())),
        "seconds_by_leg": {k: round(v) for k, v in sim.leg_s.items()},
        "walk_s_per_turn_median": round(sorted(sim.walk_turn_s)[len(sim.walk_turn_s) // 2], 1)
        if sim.walk_turn_s
        else 0,
        # The walk's calls at the documented tiers alone, back to back.
        "walk_calls_at_tier_pace_hours": round(pace_s / 3600, 1),
        "threads_stored": len(sim.threads),
        "wall_s": round(wall_s, 1),
    }


def save(path: Path, key: str, result: dict[str, Any]) -> None:
    found = json.loads(path.read_text()) if path.exists() else {}
    found[key] = result
    path.write_text(json.dumps(found, indent=2, sort_keys=True) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), action="append")
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--write-s", type=float, default=0.0)
    ap.add_argument(
        "--walk-first",
        action="store_true",
        help="weigh a change: during a first walk the older reply round takes only its floor",
    )
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    for name in args.scenario or sorted(SCENARIOS):
        shape = Shape(
            **SCENARIOS[name], days=args.days, write_s=args.write_s, walk_first=args.walk_first
        )
        result = asyncio.run(simulate(name, shape))
        print(json.dumps(result, sort_keys=True), flush=True)
        if args.out:
            first = ":walk-first" if args.walk_first else ""
            save(args.out, f"{name}:{args.days}d:write{args.write_s:g}{first}", result)


if __name__ == "__main__":
    main()
