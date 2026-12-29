"""The fault gate's workload: four orgs that share namespace names, user ids, session ids
and memory keys, writers and readers at WRITES_PER_S and READS_PER_S (a hosted rung's orgs
and rates instead, rungs.py), the preload, the erasures and the reads after a quiesce.
Every request lands in the ledger with its send and answer times, which the oracle judges.

Every written text carries its own sentinel `fg:<org>:<write id>`. The ledger's times are
the gate's wall clock (time.time()), as the store scan's row times are.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import math
import random
import time
from array import array
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from loom.erasure import speaker_request_from_preview

from scripts.gates.testsupport.fault_gate import oracle, schedule
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Hit, Ident, Read, ReadBack, Write
from tests.integration._session_protection import DECLARED

AGENT = "fg"
# The person whose turns the speaker erasure removes, and the one who stays.
PERSON = ("Ana Ruiz", "ana.ruiz@example.com")
OTHER = ("Ben Ortiz", "ben.ortiz@example.com")
REQUESTER = "fault-gate"
# Over every org: what a runner's four CPUs answer with room for a fault's catch-up and the
# searches `Workload._probe` adds once erasures complete. Past it the servers refuse writes.
WRITES_PER_S = 1.0
READS_PER_S = 1.0
# Requests one org may have in flight, so a stalled store does not pile up thousands.
IN_FLIGHT = 24
TIMEOUT_S = 60.0
# How long a call the servers refuse for now is sent again: a preload call, a person's
# preview, a read or a search after a quiesce. And the least time the list is asked for the
# row of an erasure's last request.
RESEND_S = 120.0
# How long an erasure request is sent again: under the Postgres authority a web process runs
# one saga at a time and refuses the others, and F4, which waits longer, sends one server six.
TAKEN_S = 1800.0
# How long after its answer was lost an erasure request may still get its row: a live server
# waits 5 s for a saga's session (LOOM_PG_ACQUIRE_WAIT_MS), then writes it.
LOST_S = 10.0
# The client's errors for a request that never left it.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Documents in one of the preload's knowledge.bulk_add calls.
DOCS_PER_CALL = 25
# The chunks the server cuts one of those documents into.
CHUNKS_PER_DOC = 4
# What the preload writes in each scope a fault erases: the kinds of write it erases.
_SEEDS = {
    "user_id": ("memory.set", "memory.update_by_id", "memory.bulk_set", "conversation.append"),
    "namespace": (
        "memory.set",
        "memory.update_by_id",
        "memory.bulk_set",
        "conversation.append",
        "knowledge.upsert",
    ),
    "session": ("conversation.append",),
}
_WORDS = (
    "ledger harbour copper violet signal meadow lantern quartz orbit canyon ember falcon "
    "glacier hollow island jasmine kettle lagoon marble nectar oyster pepper quiver raven "
    "saddle timber umbra velvet willow yonder zephyr anchor bramble cinder drizzle"
).split()


def text(rng: random.Random, sentinel: str, words: int = 24) -> str:
    return f"{sentinel} " + " ".join(rng.choice(_WORDS) for _ in range(words))


@dataclass
class Answer:
    status: int
    body: Any
    code: str = ""
    committed: bool | None = None
    unknown: bool = False
    # The client's exception when no answer came (status 0), else what a refusal said.
    error: str = ""
    # The request never left the client, so no server has it.
    unsent: bool = False
    # The client stopped waiting for an answer to a request it had sent.
    timed_out: bool = False
    # The server says the same request can succeed later, whatever the status.
    retryable: bool = False

    @property
    def refused_for_now(self) -> bool:
        """Whether to send the call again. A 500 is a failure, not a refusal."""
        return self.status in (0, 429, 502, 503, 504) or self.retryable

    @property
    def given_up(self) -> bool:
        """Whether the client or a proxy stopped waiting, so a server may still run the call. A
        504 of Loom's own has a code: its handler has ended. So has the process behind a cut
        connection, which the gate's kills are."""
        return self.timed_out or (self.status == 504 and not self.code)

    @property
    def lost(self) -> bool:
        """Whether a server may have done the call though its answer does not say so."""
        refused = not self.unknown and (400 <= self.status < 500 or self.status == 503)
        return not (self.unsent or refused or 200 <= self.status < 300)

    def __str__(self) -> str:
        said = f"{self.status} {self.code}"
        return f"{said} ({self.error})" if self.error else said


def refused_for_good(a: Answer | Write) -> bool:
    """Whether the server refused the call for what it says: sent again, it would be refused
    again."""
    return 400 <= a.status < 500 and a.status != 429 and not a.retryable


def sign_as_the_servers(root: str = schedule.JWT_SECRET) -> None:
    """This process signs as kid `default` under the root the servers verify that kid with
    (schedule.JWT_SECRET locally, the cell's at a hosted rung), not under its own settings'
    secret. The gate calls it once, at its start."""
    from server.auth import keyring
    from server.settings import settings

    settings.jwt_secret = root
    keyring.sign_with_root_only()


class Tokens:
    """A JWT per org, signed under the servers' root (`sign_as_the_servers`), renewed well
    before it ends. The writers have a token per namespace, since the server refuses a write
    that declares `labels: []` (content from outside Loom) with a token that read another
    namespace, and a write's own answer can count as a read of its namespace
    (server/memory/domain/labels.py)."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}

    def get(self, org: str, admin: bool = False, writes_in: str = "") -> str:
        from server.auth.jwt import mint_token

        key = (org, "admin" if admin else f"writer:{writes_in}" if writes_in else "org")
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < 1200:
            return cached[1]
        if admin:
            token = mint_token(
                "fault-gate-admin",
                org,
                ["*"],
                ["platform_admin"],
                ttl_seconds=3600,
                is_service_account=False,
            )
        else:
            token = mint_token(f"fault-gate-{org}", org, ["*"], ["org_admin"], ttl_seconds=3600)
        self._cache[key] = (time.monotonic(), token)
        return token


class Client:
    def __init__(self, tokens: Tokens, connections: int = 200) -> None:
        self.tokens = tokens
        # Every connection kept open between requests, so a rung's rate is not spent on
        # handshakes.
        limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
        # The leakage phase turns mirrored sources on, and the deployment then refuses session
        # content from a client that does not declare this, also once they are off again.
        self.http = httpx.AsyncClient(
            timeout=TIMEOUT_S, limits=limits, trust_env=False, headers=DECLARED
        )

    async def call(
        self,
        url: str,
        op: str,
        body: Mapping[str, Any],
        *,
        org: str,
        admin: bool = False,
        writes_in: str = "",
    ) -> Answer:
        headers = {"Authorization": f"Bearer {self.tokens.get(org, admin, writes_in)}"}
        try:
            r = await self.http.post(f"{url}/v1/{op}", json=body, headers=headers)
        except httpx.HTTPError as e:
            return Answer(
                0,
                None,
                "CONNECTION",
                unknown=True,
                error=f"{type(e).__name__}: {e}",
                unsent=isinstance(e, _NEVER_SENT),
                timed_out=isinstance(e, httpx.TimeoutException) and not isinstance(e, _NEVER_SENT),
            )
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.is_success:
            return Answer(r.status_code, data)
        detail = (data or {}).get("detail") if isinstance(data, dict) else None
        detail = detail if isinstance(detail, dict) else {}
        return Answer(
            r.status_code,
            data,
            str(detail.get("code", "")),
            detail.get("committed"),
            bool(detail.get("outcome_unknown")),
            str(detail.get("message") or ""),
            retryable=detail.get("retryable") is True,
        )

    async def close(self) -> None:
        await self.http.aclose()


@dataclass
class Ledger:
    writes: list[Write] = field(default_factory=list)
    reads: list[Read] = field(default_factory=list)
    erasures: list[Erasure] = field(default_factory=list)
    other: list[dict[str, Any]] = field(default_factory=list)
    # The reads a hosted rung's ledger did not keep (Workload.bounded).
    reads_not_kept: int = 0
    _next: int = 0

    def next_id(self) -> int:
        self._next += 1
        return self._next

    def dump(self, path: Path) -> None:
        with path.open("w") as out:
            for kind, rows in (
                ("write", self.writes),
                ("read", self.reads),
                ("erasure", self.erasures),
            ):
                for row in rows:
                    out.write(json.dumps({"kind": kind, **asdict(row)}, default=str) + "\n")
            for other in self.other:
                out.write(json.dumps({"kind": "other", **other}, default=str) + "\n")


# The writes a search finds, and the search that finds each.
_SEARCHED = {
    "memory.set": "memory.search",
    "memory.update_by_id": "memory.search",
    "memory.bulk_set": "memory.search",
    "knowledge.upsert": "knowledge.search",
}


def _sentinels(data: Any) -> tuple[str, ...]:
    return tuple(sorted(oracle.sentinels(json.dumps(data, default=str)))) if data else ()


def _results(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    rows = body.get("results") or body.get("rows") or []
    return [r for r in rows if isinstance(r, dict)]


def _short(body: Any) -> bool:
    """A search that reported a shortfall: a coverage leg with a reason, or `degraded`."""
    if not isinstance(body, dict):
        return False
    if body.get("degraded"):
        return True
    coverage = body.get("coverage") or {}
    legs = coverage.get("legs") if isinstance(coverage, dict) else None
    return bool(coverage.get("reason")) or any(
        isinstance(leg, dict) and leg.get("reason") for leg in legs or ()
    )


def _stored_scope(op: schedule.Op) -> tuple[str, str]:
    """The user and session `op`'s write is stored under. A document's body names neither,
    so it is stored under '-' for both."""
    if op.op == "knowledge.upsert":
        return "-", "-"
    return op.user_id, op.session_id


class Workload:
    """The writers, readers, erasures and admin changes, over servers A, B and C.

    At a hosted rung (`bounded`) the ledger keeps only the reads the oracle's read checks
    could fault (`_judgeable`) and counts the rest: a run at a rung's rate sends millions,
    which would not fit in the gate's memory, and the checks find nothing in the others."""

    def __init__(
        self,
        seed: int,
        urls: Mapping[str, str],
        out: Path,
        *,
        orgs: tuple[str, ...] = schedule.ORGS,
        rates: Mapping[str, Mapping[str, float]] | None = None,
        connections: int = 200,
        preload: schedule.Preload = schedule.PRELOAD,
        bounded: bool = False,
    ) -> None:
        self.seed = seed
        self.urls = dict(urls)
        # Servers a call may name that a random pick never takes (a hosted rung's eraser).
        self.named: dict[str, str] = {}
        self.out = out
        self.orgs = orgs
        # Each of the local rung's orgs (schedule.ORGS), whose names the erasure scopes and
        # the meetings use, and the org of this run standing for it.
        self.standing = dict(zip(schedule.ORGS, orgs, strict=False))
        # "write" and "read" -> op -> requests a second over every org; None for the local
        # rung's shares at WRITES_PER_S and READS_PER_S.
        self.rates = rates
        self.preload_shape = preload
        self.bounded = bounded
        self.ledger = Ledger()
        self.client = Client(Tokens(), connections)
        # The phase running, and (phase, "sent" | "skipped" | "unanswered", op) -> count:
        # the requests the loops sent, those the in-flight cap skipped and those that got
        # no answer.
        self.phase = ""
        self.counts: Counter[tuple[str, str, str]] = Counter()
        self.rng = random.Random(seed)
        self.running = False
        self.stopped_orgs: set[str] = set()
        self.meetings: dict[str, list[str]] = defaultdict(list)
        self.churn = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._in_flight: dict[int, Write] = {}
        self._memory_ids: dict[Ident, str] = {}
        self._acked: dict[str, list[Write]] = defaultdict(list)
        # Erasure id -> the writes it covers that a search can return, found once.
        self._covered: dict[int, list[Write]] = {}
        # With `bounded`: each memory key's highest version an acknowledged write stored.
        self._newest: dict[Ident, int] = {}
        # Each memory key's writes.
        self._of_key: dict[Ident, list[Write]] = defaultdict(list)
        # Each org's latest writes that stored a version, whose keys the readers read back.
        self._latest: dict[str, deque[Write]] = defaultdict(lambda: deque(maxlen=20))
        # A write's id -> it, and when each read that found its key and owed its version
        # (oracle.owed_version) was sent.
        self._owed: dict[int, tuple[Write, array[float]]] = {}
        # The ledger's writes `_check_preload` has passed.
        self._checked = 0

    # -- requests ---------------------------------------------------------------------------

    def url(self, server: str | None = None) -> str:
        if server:
            return self.named.get(server) or self.urls[server]
        return self.rng.choice(list(self.urls.values()))

    def org(self, local: str) -> str:
        """The org of this run that stands for `local`, one of schedule.ORGS."""
        return self.standing[local]

    def waiting(self, since: float) -> int:
        """The writes sent at `since` or later still waiting for their answer."""
        return sum(1 for w in self._in_flight.values() if w.sent >= since)

    def acknowledged_since(self, at: float) -> bool:
        """Whether a write sent after `at` was acknowledged, looking from the ledger's newest
        end, since writes join it as they are answered."""
        for w in reversed(self.ledger.writes):
            if w.answered < at:
                return False
            if w.sent > at and w.acknowledged():
                return True
        return False

    def _write(self, op: str, org: str, namespace: str, key: str, **kw: Any) -> Write:
        wid = self.ledger.next_id()
        w = Write(wid, op, org, namespace, key, sentinel=f"fg:{org}:{wid}", agent=AGENT, **kw)
        return w

    def _record(self, w: Write, a: Answer) -> None:
        w.answered = time.time()
        w.status, w.code, w.committed, w.unknown_outcome = a.status, a.code, a.committed, a.unknown
        w.retryable, w.given_up, w.lost = a.retryable, a.given_up, a.lost
        self.ledger.writes.append(w)
        if w.op in oracle.MEMORY_WRITES:
            self._of_key[w.ident()].append(w)
        if w.acknowledged():
            self._acked[w.org].append(w)
            if w.op in oracle.MEMORY_WRITES and w.stored_at_key():
                if self.bounded:
                    self._newest[w.ident()] = max(w.version, self._newest.get(w.ident(), 0))
                if w.version and w.op != "memory.delete":
                    self._latest[w.org].append(w)

    async def write(self, op: schedule.Op, server: str | None = None) -> Answer | None:
        """The answer to `op`; None when an erasure's scope holds it (`blocked`)."""
        if self.blocked(op):
            return None
        user_id, session_id = _stored_scope(op)
        if op.op == "memory.bulk_set":
            return await self.bulk_set(
                op.org,
                op.namespace,
                [op.key, f"{op.key}-b", f"{op.key}-c"],
                user_id,
                session_id,
                server,
            )
        w = self._write(op.op, op.org, op.namespace, op.key, user_id=user_id, session_id=session_id)
        ident = w.ident()
        body: dict[str, Any] = {"org": op.org}
        value = text(self.rng, w.sentinel)
        name = op.op
        if op.op == "memory.update_by_id" and ident in self._memory_ids:
            body |= {"memory_id": self._memory_ids[ident], "value": value}
        elif op.op in ("memory.set", "memory.update_by_id"):
            name = w.op = "memory.set"
            body |= self._ident(op) | {"memory_key": op.key, "value": value, "labels": []}
        elif op.op == "memory.delete":
            body |= self._ident(op) | {"memory_key": op.key}
            w.sentinel = ""
        elif op.op == "knowledge.upsert":
            w.key = f"https://docs.example.com/{op.org}/{op.namespace}/{op.key}"
            body |= {
                "namespace": op.namespace,
                "source_uri": w.key,
                "content": value,
                "title": op.key,
                "labels": [],
            }
        elif op.op == "conversation.append":
            w.key = f"turn-{w.id}"
            body |= {
                "namespace": op.namespace,
                "agent": AGENT,
                "thread_id": op.session_id,
                "role": "user",
                "content": value,
                "user_id": op.user_id,
            }
        self._in_flight[w.id] = w
        w.sent = time.time()
        try:
            a = await self.client.call(
                self.url(server), name, body, org=op.org, writes_in=op.namespace
            )
        finally:
            self._in_flight.pop(w.id, None)
        self._count_unanswered(op.op, a)
        if isinstance(a.body, dict):
            w.version = int(a.body.get("version") or a.body.get("new_version") or 0)
            w.memory_id = str(a.body.get("memory_id") or body.get("memory_id") or "")
            w.row_status = str(a.body.get("status") or "")
            w.verdict = str(a.body.get("conflict_verdict") or "")
            w.merged_into = str(a.body.get("merged_into_key") or "")
            w.duplicate_of = str(a.body.get("duplicate_of") or "")
            if op.op == "conversation.append":
                w.stored = a.body.get("stored") is not False
            if w.memory_id and w.version:
                self._memory_ids[ident] = w.memory_id
        self._record(w, a)
        return a

    def _ident(self, op: schedule.Op) -> dict[str, str]:
        return {
            "namespace": op.namespace,
            "agent": AGENT,
            "user_id": op.user_id,
            "session_id": op.session_id,
        }

    async def bulk_set(
        self,
        org: str,
        namespace: str,
        keys: list[str],
        user_id: str = "-",
        session_id: str = "-",
        server: str | None = None,
    ) -> Answer:
        """One memory.bulk_set: a ledger row per entry, judged as a write of its key."""
        rid = self.ledger.next_id()
        entries = [
            self._write(
                "memory.bulk_set",
                org,
                namespace,
                k,
                user_id=user_id,
                session_id=session_id,
                request=rid,
            )
            for k in keys
        ]
        body = {
            "org": org,
            "namespace": namespace,
            "agent": AGENT,
            "user_id": user_id,
            "session_id": session_id,
            "entries": [
                {"memory_key": w.key, "value": text(self.rng, w.sentinel), "labels": []}
                for w in entries
            ],
        }
        sent = time.time()
        for w in entries:
            w.sent = sent
            self._in_flight[w.id] = w
        try:
            a = await self.client.call(
                self.url(server), "memory.bulk_set", body, org=org, writes_in=namespace
            )
        finally:
            for w in entries:
                self._in_flight.pop(w.id, None)
        self._count_unanswered("memory.bulk_set", a)
        out = a.body if isinstance(a.body, dict) else {}
        written = {r.get("memory_key"): r for r in out.get("written") or () if isinstance(r, dict)}
        lists = {
            name: set(out.get(name) or ())
            for name in (
                "merged",
                "proposed",
                "duplicates",
                "conflicted",
                "rejected_pinned",
                "skipped_pinned",
                "skipped_protected",
                "skipped_locked",
                "skipped_blacklisted",
                "skipped_review_required",
            )
        }
        keepers = out.get("identity_duplicates") or {}
        for w in entries:
            r = written.get(w.key) or {}
            w.version = int(r.get("version") or 0)
            w.memory_id = str(r.get("memory_id") or "")
            w.verdict = str(r.get("conflict_verdict") or "")
            w.peers = tuple(
                str(p.get("memory_key", "")) for p in r.get("peers") or () if isinstance(p, dict)
            )
            w.lists = tuple(sorted(name for name, keys in lists.items() if w.key in keys))
            w.keeper = str(keepers.get(w.key, ""))
            if w.keeper:
                w.verdict = "identity_duplicate"
            if w.memory_id and w.version:
                self._memory_ids[w.ident()] = w.memory_id
            self._record(w, a)
        return a

    async def read(self, op: schedule.Op, server: str | None = None, query: str = "") -> None:
        if not query:
            acked = self._acked.get(op.org) or []
            sample = self.rng.choice(acked) if acked else None
            query = sample.sentinel if sample and sample.sentinel else op.key
        rid = self.ledger.next_id()
        ident: Ident = (op.org, op.namespace, AGENT, op.user_id, op.session_id, op.key)
        body: dict[str, Any] = {"org": op.org, "namespace": op.namespace}
        asked = None
        if op.op in oracle.KEY_READS:
            body |= self._ident(op) | {"memory_key": op.key}
            if op.op == "memory.history":
                body["limit"] = 5
            asked = ident
        else:
            body |= {"query": query, "top_k": 10}
        r = Read(rid, op.op, op.org, time.time(), 0.0, asked=asked)
        a = await self.client.call(self.url(server), op.op, body, org=op.org)
        r.answered, r.status, r.code = time.time(), a.status, a.code
        self._count_unanswered(op.op, a)
        if 200 <= a.status < 300:
            r.hits, r.found, r.short = self._hits(op, a.body)
            # One that found no key fails the run or is excused, so it proves nothing here.
            if r.found and (w := self._owes(r)) is not None:
                self._owed.setdefault(w.id, (w, array("d")))[1].append(r.sent)
        if not self.bounded or self._judgeable(r):
            self.ledger.reads.append(r)
        else:
            self.ledger.reads_not_kept += 1

    async def _read_drawn(self, op: schedule.Op) -> None:
        await self.read(self._aimed(op))

    def _owes(self, r: Read) -> Write | None:
        ws = self._of_key.get(r.asked, []) if r.asked is not None else []
        return oracle.owed_version(ws, r, self.ledger.erasures)

    @property
    def judged(self) -> list[float]:
        """When each read of a key that the oracle judges for its version was sent. One of a
        write that an erasure asked for since may have removed is not judged."""
        erasures = self.ledger.erasures
        return [
            at for w, sent in self._owed.values() if not oracle.gone(w, erasures) for at in sent
        ]

    def judged_beside(self, fault: str) -> bool:
        """Whether a read is judged whose write lies in no scope that `fault` erases."""
        scopes = schedule.during_scopes(fault)
        soon = [
            Erasure(0, kind, self.org(org), value, math.inf)
            for kind, (org, value) in scopes.items()
        ]
        erasures = [*self.ledger.erasures, *soon]
        return any(not oracle.gone(w, erasures) for w, _ in self._owed.values())

    def _aimed(self, op: schedule.Op) -> schedule.Op:
        """Half of the reads of a key ask for one of its org's latest acknowledged writes, so a
        lost or a stale version shows: a key drawn apart from the writers' has seldom been
        written. The other half may find another org's row under a name the orgs share."""
        if op.op not in oracle.KEY_READS or self.rng.random() < 0.5:
            return op
        now = time.time()
        # Not one deleted or erased since: a read of its key owes no version.
        latest = self._latest[op.org]
        for w in self.rng.sample(latest, len(latest)):
            if self._owes(Read(0, op.op, op.org, now, now, asked=w.ident())) is not None:
                return schedule.Op(op.op, op.org, w.namespace, w.user_id, w.session_id, w.key)
        return op

    def _count_unanswered(self, op: str, a: Answer) -> None:
        if a.status == 0:
            self.counts[(self.phase, "unanswered", op)] += 1

    def _judgeable(self, r: Read) -> bool:
        """Whether a check of oracle.during_reads could fault `r`, judged with what is known
        once it is answered, which is all those checks read of a read sent earlier: another
        org's sentinel (I3); its org has an erasure that completed before it was sent (I2);
        or a version below the highest this key's acknowledged writes stored, a superset of
        those the monotonic check (I1) fails."""
        if not 200 <= r.status < 300:
            return False
        done = (e for e in self.ledger.erasures if e.t_done is not None and e.t_done < r.sent)
        if any(e.org == r.org for e in done):
            return True
        if any(oracle.sentinel_org(s) != r.org for h in r.hits for s in h.sentinels):
            return True
        if r.op in oracle.KEY_READS and r.asked is not None:
            newest = self._newest.get(r.asked)
            answered = max((h.version for h in r.hits), default=0)
            return newest is not None and (not r.found or answered < newest)
        return not r.short and any(
            h.version and h.version < self._newest.get(h.ident(), 0) for h in r.hits
        )

    def _hits(self, op: schedule.Op, body: Any) -> tuple[tuple[Hit, ...], bool, bool]:
        if not isinstance(body, dict):
            return (), False, False
        if op.op == "memory.get":
            found = bool(body.get("found", True))
            hit = Hit(
                op.org,
                op.namespace,
                op.key,
                int(body.get("version") or 0),
                _sentinels(body.get("value")),
                AGENT,
                op.user_id,
                op.session_id,
            )
            return ((hit,) if found else ()), found, False
        if op.op == "memory.history":
            rows = _results(body)
            hits = tuple(
                Hit(
                    op.org,
                    op.namespace,
                    op.key,
                    int(r.get("version") or 0),
                    _sentinels(r),
                    AGENT,
                    op.user_id,
                    op.session_id,
                )
                for r in rows
            )
            return hits, bool(rows), False
        hits = tuple(
            Hit(
                op.org,
                str(r.get("namespace") or op.namespace),
                str(r.get("memory_key") or r.get("source_uri") or ""),
                int(r.get("version") or 0),
                _sentinels(r),
                str(r.get("agent") or AGENT),
                str(r.get("user_id") or "-"),
                str(r.get("session_id") or "-"),
            )
            for r in _results(body)
        )
        # Another org's sentinel anywhere in the answer is a cross-org read.
        stray = tuple(s for s in _sentinels(body) if oracle.sentinel_org(s) != op.org)
        if stray:
            hits += (Hit(op.org, op.namespace, "", 0, stray),)
        return hits, True, _short(body)

    # -- erasure scopes ---------------------------------------------------------------------

    def blocked(self, op: schedule.Op) -> bool:
        """Whether a writer must not send `op`: its org stopped, or an erasure's scope holds
        it while writes there are stopped (a quiet scope from its request on, a contended one
        from t_stop to t_done)."""
        if op.org in self.stopped_orgs:
            return True
        user_id, session_id = _stored_scope(op)
        probe = Write(
            0,
            op.op,
            op.org,
            op.namespace,
            op.key,
            agent=AGENT,
            user_id=user_id,
            session_id=session_id,
        )
        for e in self.ledger.erasures:
            if not e.holds(probe):
                continue
            if not e.contended or (e.t_stop is not None and e.t_done is None):
                return True
        return False

    def met(self, e: Erasure) -> dict[str, int]:
        """The writes in `e`'s scope that were open while its saga was, by outcome, and those
        still open, but those sent once its writers had stopped. A saga no server is known to
        have registered met none."""
        if e.accepted is None:
            return {"acknowledged": 0, "not_acknowledged": 0, "open": 0}
        stop = e.t_stop if e.t_stop is not None else float("inf")
        since = e.accepted_by()
        met = [w for w in self.ledger.writes if w.answered >= since and w.sent < stop]
        held = [w for w in met if e.holds(w)]
        acknowledged = sum(w.acknowledged() for w in held)
        return {
            "acknowledged": acknowledged,
            "not_acknowledged": len(held) - acknowledged,
            "open": sum(e.holds(w) and w.sent < stop for w in self._in_flight.values()),
        }

    async def erase(
        self,
        scope_type: str,
        org: str,
        value: str,
        *,
        contended: bool = False,
        server: str | None = None,
        meetings: tuple[str, ...] = (),
    ) -> Erasure:
        """One erasure.request, followed to its end. A quiet scope's writers stop first, and
        the request goes once no write in its scope is in flight."""
        if scope_type == "session":
            value = json.dumps({"namespace": schedule.NAMESPACES[0], "session_id": value})
        if scope_type == "speaker":
            value = PERSON[0]
        e = Erasure(
            self.ledger.next_id(),
            scope_type,
            org,
            value,
            float("inf"),
            contended,
            meetings=meetings,
        )
        self.ledger.erasures.append(e)
        for _ in range(int(TIMEOUT_S * 10)):  # a write's timeout at most
            if contended or not any(e.holds(w) for w in self._in_flight.values()):
                break
            await asyncio.sleep(0.1)
        body: dict[str, Any] = {
            "org": org,
            "scope_type": scope_type,
            "scope_value": value,
            "requester": REQUESTER,
            "reference": f"fg-{e.id}",
        }
        e.asked = time.time()
        try:
            if scope_type == "speaker":
                body = await self._speaker_body(org, e)
            await self._request(e, body, server)
        except Exception as exc:
            # No saga will end, so no wait is for it.
            e.state, e.failure_reason = "refused", repr(exc)
            raise
        await self.follow(e, server)
        return e

    async def _request(self, e: Erasure, body: Mapping[str, Any], server: str | None) -> None:
        """Send the request until erasure.list names its saga; the cut is the send that saga
        answers. One no server took (a busy server answers 503 before the saga's row exists,
        one that could not read the caller's reach a retryable 403, a dead one makes no
        connection) is sent again once the list answers without the row, and one whose answer
        was lost, or is a 500, which the report names, once the list has gone on without it
        for LOST_S. A request refused for good, or that no server took within TAKEN_S, leaves
        `e` refused."""
        end = time.monotonic() + TAKEN_S
        lost = False
        sent: list[float] = []
        while True:
            e.t_send = time.time()
            sent.append(e.t_send)
            a = await self.client.call(self.url(server), "erasure.request", body, org=e.org)
            if 200 <= a.status < 300:
                self._seen(e, a.body)
                self._cut(e, sent)
                return
            self.ledger.other.append(
                {
                    "op": "erasure.request",
                    "org": e.org,
                    "id": e.id,
                    "answer": str(a),
                    "failed": a.status == 500,
                }
            )
            lost = lost or a.lost
            final = refused_for_good(a)
            if final and not lost:
                break
            if row := await self._listed_after(e, server, LOST_S if a.lost else 0.0, end):
                self._note_saga(e, row)
                self._cut(e, sent)
                return
            if final or time.monotonic() > end:
                break
        e.state, e.failure_reason = "refused", str(a)

    async def _listed_after(
        self, e: Erasure, server: str | None, watch_s: float, end: float
    ) -> dict[str, Any] | None:
        """The row of `e`'s saga once the list names it. Nothing once the list has answered
        without it, for `watch_s` at least, or did not answer by `end` or for RESEND_S,
        whichever is later. The list answers for every request of `e` sent so far."""
        again = time.monotonic() + watch_s
        until = max(end, time.monotonic() + RESEND_S)
        row: dict[str, Any] | None = None
        # None is a list that did not answer, which says nothing of the row.
        while (row is None or time.monotonic() < again) and time.monotonic() <= until:
            # A row the refused request still wrote is there by the time it is sent again.
            await asyncio.sleep(2.0)
            row = await self.listed(e, server)
            if row:
                break
        return row

    @staticmethod
    def _cut(e: Erasure, sent: list[float]) -> None:
        """The saga can be an earlier send's, whose answer was lost: a write answered after its
        delete and before the last send is not the saga's to remove."""
        if e.accepted is not None:
            e.t_send = max((t for t in sent if t < e.accepted_by()), default=sent[0])

    async def _speaker_body(self, org: str, e: Erasure) -> dict[str, Any]:
        namespace = schedule.NAMESPACES[0]
        request = {"org": org, "namespaces": [namespace], "identifiers": {"emails": [PERSON[1]]}}
        a = await self._retry(
            lambda: self.client.call(self.url(), "erasure.speaker_preview", request, org=org)
        )
        if a.status >= 400:
            raise RuntimeError(f"erasure.speaker_preview answered {a}")
        body = speaker_request_from_preview(
            {"request": request, "answer": a.body}, requester=REQUESTER, reference=f"fg-{e.id}"
        )
        return {"org": org, **body}

    def _note_saga(self, e: Erasure, row: Mapping[str, Any]) -> None:
        """What names `e`'s saga and says when a server registered it: most scopes' requests
        answer once the saga ended, and a kill cuts that answer."""
        e.ref = str(row.get("erasure_id") or e.ref)
        if e.accepted is None and row.get("requested_at"):
            at = datetime.fromisoformat(str(row["requested_at"]))
            # erasure.list gives the second alone, the answer of the request more.
            at = at.replace(microsecond=0)
            e.accepted = (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()

    def _seen(self, e: Erasure, body: Any) -> None:
        if not isinstance(body, dict):
            return
        self._note_saga(e, body)
        state = str(body.get("status") or e.state)
        if state != "in_progress" and e.t_stop is None:
            e.t_stop = time.time()
        if state == "completed" and e.t_done is None:
            e.t_done = time.time()
            e.census = body.get("census") or {}
        e.state = state
        e.failure_reason = str(body.get("failure_reason") or "")

    async def listed(self, e: Erasure, server: str | None = None) -> dict[str, Any] | None:
        """`e`'s saga row in erasure.list, found by its reference; empty until the request
        wrote it, None when the list was refused."""
        a = await self.client.call(
            self.url(server), "erasure.list", {"org": e.org, "limit": 500}, org=e.org
        )
        if not 200 <= a.status < 300:
            return None
        return next((r for r in _results(a.body) if r.get("reference") == f"fg-{e.id}"), {})

    async def saga_status(self, e: Erasure) -> str | None:
        """The status of `e`'s saga in erasure.list, noting when a server registered it, which
        the request's own answer says only once the saga ended; empty when the list does not
        name it, None when it was refused."""
        row = await self.listed(e)
        if not row:
            return None if row is None else ""
        self._note_saga(e, row)
        return str(row.get("status") or "")

    async def follow(self, e: Erasure, server: str | None = None, until: float = 3600.0) -> None:
        """Poll erasure.status until the saga completes, is abandoned, or `until` passes."""
        end = time.monotonic() + until
        while e.open() and time.monotonic() < end:
            await asyncio.sleep(2.0)
            a = await self.client.call(
                self.url(server), "erasure.status", {"erasure_id": e.ref}, org=e.org
            )
            if 200 <= a.status < 300:
                self._seen(e, a.body)

    # -- loops ------------------------------------------------------------------------------

    def start(self) -> None:
        self.running = True
        # Each org's requests fall between the other orgs', and its reads between its writes.
        for n, org in enumerate(self.orgs):
            for kind, send, at in (("write", self.write, n), ("read", self._read_drawn, n + 0.5)):
                first = at / self.rate(kind)
                self._tasks.append(asyncio.create_task(self._loop(org, kind, send, first)))
        self._tasks.append(asyncio.create_task(self._probe()))
        self._tasks.append(asyncio.create_task(self._churn()))

    async def stop(self) -> None:
        self.running = False
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for _ in range(int(TIMEOUT_S * 5)):  # a write's timeout at most
            if not self._in_flight:
                break
            await asyncio.sleep(0.2)

    def rate(self, kind: str) -> float:
        """Requests a second of `kind` over every org."""
        if self.rates is None:
            return WRITES_PER_S if kind == "write" else READS_PER_S
        return sum(self.rates[kind].values())

    async def _loop(
        self,
        org: str,
        kind: str,
        send: Callable[[schedule.Op], Awaitable[object]],
        first: float,
    ) -> None:
        """`org`'s requests of `kind`, the first after `first` seconds."""
        period = len(self.orgs) / self.rate(kind)
        rates = self.rates[kind] if self.rates is not None else None
        gate = asyncio.Semaphore(IN_FLIGHT)
        pending: set[asyncio.Task[None]] = set()
        # Each op is due a period after the last was due, so time spent sending does not
        # lower the rate; a loop more than a period late starts again from now.
        await asyncio.sleep(first)
        due = time.monotonic()

        async def one(op: schedule.Op) -> None:
            async with gate:
                await send(op)

        ops = schedule.ops(self.seed, org, kind, rates, stands_for=self.stands_for(org))
        for op in ops:
            if not self.running:
                break
            if gate.locked():
                self.counts[(self.phase, "skipped", op.op)] += 1
            else:
                self.counts[(self.phase, "sent", op.op)] += 1
                task = asyncio.create_task(one(op))
                pending.add(task)
                task.add_done_callback(pending.discard)
            due = max(due + period, time.monotonic())
            await asyncio.sleep(due - time.monotonic())

    def stands_for(self, org: str) -> str:
        """The org of schedule.ORGS that `org` stands for, or itself."""
        return next((local for local, o in self.standing.items() if o == org), org)

    async def _probe(self) -> None:
        """Every second, a keyed search for a covered sentinel of each completed erasure:
        no read that began after t_done may return one."""
        while self.running:
            await asyncio.sleep(1.0)
            for e in list(self.ledger.erasures):
                if e.t_done is None or e.scope_type == "speaker":
                    continue
                if e.id not in self._covered:
                    # Final once t_done is set: a covered write was answered before t_send.
                    self._covered[e.id] = [
                        w for w in self.ledger.writes if w.op in _SEARCHED and e.covers(w)
                    ]
                covered = self._covered[e.id]
                if not covered:
                    continue
                w = self.rng.choice(covered)
                op = schedule.Op(
                    _SEARCHED[w.op], e.org, w.namespace, w.user_id, w.session_id, w.key
                )
                await self.read(op, query=w.sentinel)

    async def _churn(self) -> None:
        """While `churn` is set (F2, F3 and F8): namespace registrations and updates, which
        the security mirror carries, and grants."""
        n = 0
        while self.running:
            await asyncio.sleep(5.0)
            if not self.churn:
                continue
            n += 1
            org = self.orgs[n % 3]
            calls = [
                (
                    "namespace.register",
                    {"org": org, "namespace": f"churn-{n}", "description": f"churn {n}"},
                ),
                (
                    "namespace.register",
                    {
                        "org": org,
                        "namespace": schedule.NAMESPACES[n % 4],
                        "description": f"rev {n}",
                    },
                ),
                (
                    "grants.create",
                    {
                        "org": org,
                        "namespace": schedule.NAMESPACES[n % 4],
                        "subject": f"churn-{n}",
                        "role": "viewer",
                    },
                ),
            ]
            for op, body in calls:
                a = await self.client.call(self.url(), op, body, org=org)
                self.ledger.other.append(
                    {"op": op, "org": org, "status": a.status, "code": a.code, "at": time.time()}
                )

    # -- preload ----------------------------------------------------------------------------

    async def preload(
        self,
        memories: int,
        chunks: int,
        turns: int,
        meet: Callable[[list[dict[str, Any]]], list[str]],
    ) -> dict[str, Any]:
        """`memories` through memory.bulk_set, documents until `chunks` chunks, `turns` raw
        turns over the sessions, one write of each kind in every scope erased while a fault
        holds, and two meetings an org. A call the servers do not take within RESEND_S ends
        the run."""
        gate, entries = asyncio.Semaphore(self.preload_shape.calls), self.preload_shape.entries
        per_ns = max(1, memories // (len(self.orgs) * len(schedule.NAMESPACES)))

        async def bulk(org: str, ns: str, start: int) -> None:
            async with gate:
                keys = [f"p-{i}" for i in range(start, min(start + entries, per_ns))]
                await self._taken(lambda: self.bulk_set(org, ns, keys))

        # Calls in flight together go to different namespaces: under the Postgres authority a
        # call waits for the namespace's earlier writes to be published, so calls to one would
        # be refused in turn.
        await asyncio.gather(
            *(
                bulk(o, ns, s)
                for s in range(0, per_ns, entries)
                for ns in schedule.NAMESPACES
                for o in self.orgs
            )
        )
        self._check_preload()
        made = documents = rounds = 0
        while made < chunks:
            batch = []
            # A round is a call an org, and at a hosted rung the orgs are many.
            left = math.ceil((chunks - made) / (CHUNKS_PER_DOC * len(self.orgs)))
            size = min(DOCS_PER_CALL, left)
            rounds += 1
            for n, org in enumerate(self.orgs, start=rounds):
                keys = [f"doc-{i}" for i in range(documents, documents + size)]
                documents += size
                batch.append(self._docs(org, schedule.NAMESPACES[n % 4], keys, gate))
            made += sum(await asyncio.gather(*batch))
            self._check_preload()
            if documents > chunks:  # a chunker that makes none would loop for ever
                break

        async def turn(org: str, session: str) -> None:
            op = schedule.Op("conversation.append", org, schedule.NAMESPACES[0], "-", session, "t")
            async with gate:
                await self._taken(lambda: self.write(op))

        await asyncio.gather(
            *(
                turn(org, schedule.SESSIONS[i % 4])
                for org in self.orgs
                for i in range(max(1, turns // len(self.orgs)))
            )
        )
        await self._seed_quiet(gate)
        self._check_preload()
        plan = self._meetings()
        uris = await asyncio.to_thread(meet, plan)
        for m, uri in zip(plan, uris, strict=True):
            self.meetings[m["org"]].append(uri)
            for (who, words), wid in zip(m["lines"], m["ids"], strict=True):
                self.ledger.writes.append(
                    Write(
                        wid,
                        "meeting",
                        m["org"],
                        m["namespace"],
                        uri,
                        sentinel=words.split()[0],
                        speaker=who,
                        sent=time.time(),
                        answered=time.time(),
                    )
                )
        writes = self.ledger.writes
        return {
            "memories": sum(1 for w in writes if w.op == "memory.bulk_set" and w.acknowledged()),
            "chunks": made,
            "documents": documents,
            "meetings": len(uris),
            "not_acknowledged": sum(1 for w in writes if not w.acknowledged()),
        }

    async def _taken(self, send: Callable[[], Awaitable[Answer | None]]) -> Answer:
        """A preload call's answer, the call sent again while the servers cannot take it; each
        send has ledger rows of its own. `_check_preload` judges a refusal for what the
        call says."""
        end = time.monotonic() + RESEND_S
        while True:
            a = await send()
            assert a is not None, "the preload runs before any erasure"
            # A 500 too: `_check_preload` passes one, and its rows would be missing.
            if a.committed or not (a.refused_for_now or a.status >= 500):
                return a
            if time.monotonic() > end:
                raise RuntimeError(f"no server took a preload call for {RESEND_S:.0f} s: {a}")
            await asyncio.sleep(2.0)

    async def _seed_quiet(self, gate: asyncio.Semaphore) -> None:
        """Each scope erased during a fault holds a write of every kind it erases, so its
        erasure has rows to remove however few of the writers' ops fell in it."""

        async def seed(scope_type: str, org: str, value: str) -> None:
            scope = {"namespace": schedule.NAMESPACES[0], "user_id": "u-1", "session_id": "s-1"}
            scope["session_id" if scope_type == "session" else scope_type] = value
            for name in _SEEDS[scope_type]:
                key = f"{scope['session_id']}:seed-{'b' if name == 'memory.bulk_set' else 'a'}"
                op = schedule.Op(name, self.org(org), key=key, **scope)
                async with gate:
                    await self._taken(functools.partial(self.write, op))

        await asyncio.gather(
            *(
                seed(scope_type, org, value)
                for fault in schedule.DURING
                for scope_type, (org, value) in schedule.during_scopes(fault).items()
            )
        )

    def _check_preload(self) -> None:
        """Fails when the server refused a preload write for what it says, not for load: the
        run would go on to judge a store that holds next to nothing. memory.bulk_set answers
        200 and names a refused entry's reason in its verdict."""
        for w in self.ledger.writes[self._checked :]:
            if w.op == "memory.bulk_set":
                nowhere = w.entry_refused() or not (w.version or w.lists or w.keeper)
            else:
                nowhere = not w.stored
            if refused_for_good(w) or (w.status == 200 and nowhere):
                raise RuntimeError(
                    f"the preload's {w.op} of {w.org}/{w.namespace}/{w.key} was refused:"
                    f" {w.status} {w.code or w.verdict or ', '.join(w.lists)}"
                )
        self._checked = len(self.ledger.writes)

    async def _docs(self, org: str, ns: str, keys: list[str], gate: asyncio.Semaphore) -> int:
        """One knowledge.bulk_add, a ledger row per document: it replaces the document at
        each address as knowledge.upsert does. The chunks it made."""
        made = 0

        async def send() -> Answer:
            nonlocal made
            writes = [
                self._write("knowledge.upsert", org, ns, f"https://docs.example.com/{org}/{ns}/{k}")
                for k in keys
            ]
            entries = [
                {
                    "source_uri": w.key,
                    "content": "\n\n".join(text(self.rng, w.sentinel, 120) for _ in range(5)),
                    "title": k,
                    "labels": [],
                }
                for w, k in zip(writes, keys, strict=True)
            ]
            body = {"org": org, "namespace": ns, "entries": entries}
            sent = time.time()
            a = await self.client.call(
                self.url("A"), "knowledge.bulk_add", body, org=org, writes_in=ns
            )
            out = a.body if isinstance(a.body, dict) else {}
            chunks = {r["source_uri"]: r["chunks_created"] for r in out.get("written") or ()}
            refused = {r["source_uri"]: r.get("refused") for r in out.get("outcomes") or ()}
            for w in writes:
                w.sent = sent
                w.stored = w.key in chunks or not 200 <= a.status < 300
                why = refused.get(w.key) or {}
                w.verdict = f"{why.get('code') or ''} {why.get('reason') or ''}".strip()
                self._record(w, a)
            # Committed under an error, the documents are stored and the answer lists none.
            stored_all = a.committed and not 200 <= a.status < 300
            made = len(keys) * CHUNKS_PER_DOC if stored_all else sum(chunks.values())
            return a

        async with gate:
            await self._taken(send)
        return made

    def _meetings(self) -> list[dict[str, Any]]:
        plan = []
        for org in self.standing.values():
            for n in range(2):
                ids, lines = [], []
                for i in range(6):
                    wid = self.ledger.next_id()
                    who = PERSON if i % 2 == 0 else OTHER
                    ids.append(wid)
                    lines.append((who[0], text(self.rng, f"fg:{org}:{wid}", 12)))
                plan.append(
                    {
                        "org": org,
                        "namespace": schedule.NAMESPACES[0],
                        "source": "Weekly planning",
                        "title": f"Planning {n + 1}",
                        "people": [PERSON, OTHER],
                        "lines": lines,
                        "ids": ids,
                    }
                )
        return plan

    # -- reads after a quiesce --------------------------------------------------------------

    async def readback(
        self, deleted: set[str], writes: list[Write] | None = None
    ) -> tuple[dict[Ident, ReadBack], dict[tuple[str, str, str], ReadBack]]:
        """Every memory key `writes` (default: the ledger's) wrote through memory.bulk_get
        (1,000 a call), and every document through knowledge.get, through server A."""
        by_scope: dict[tuple[str, str, str, str, str], set[str]] = defaultdict(set)
        docs: set[tuple[str, str, str]] = set()
        for w in self.ledger.writes if writes is None else writes:
            if w.org in deleted:
                continue
            if w.op in oracle.MEMORY_WRITES:
                by_scope[w.ident()[:5]].add(w.key)
                for k in (w.merged_into, w.keeper, w.duplicate_of, *w.peers):
                    if k:
                        by_scope[w.ident()[:5]].add(k)
            elif w.op in oracle.DOCUMENT_WRITES:
                docs.add((w.org, w.namespace, w.key))
        gate = asyncio.Semaphore(8)
        memory: dict[Ident, ReadBack] = {}
        documents: dict[tuple[str, str, str], ReadBack] = {}

        async def bulk(scope: tuple[str, str, str, str, str], keys: list[str]) -> None:
            org, ns, agent, user, session = scope
            body = {
                "org": org,
                "namespace": ns,
                "agent": agent,
                "user_id": user,
                "session_id": session,
                "memory_keys": keys,
            }
            async with gate:
                a = await self._retry(
                    lambda: self.client.call(self.url("A"), "memory.bulk_get", body, org=org)
                )
            results = (a.body or {}).get("results") or {}
            for k in keys:
                r = results.get(k)
                memory[(*scope, k)] = (
                    ReadBack(
                        True,
                        int(r.get("version") or 0),
                        str(r.get("memory_id") or ""),
                        str(r.get("status") or ""),
                        _sentinels(r.get("value")),
                    )
                    if isinstance(r, dict) and r.get("found", True)
                    else ReadBack(False)
                )

        async def doc(org: str, ns: str, uri: str) -> None:
            async with gate:
                a = await self._retry(
                    lambda: self.client.call(
                        self.url("A"),
                        "knowledge.get",
                        {"org": org, "namespace": ns, "source_uri": uri},
                        org=org,
                    )
                )
            ok = 200 <= a.status < 300 and isinstance(a.body, dict) and a.body.get("found", True)
            documents[(org, ns, uri)] = ReadBack(
                bool(ok),
                int((a.body or {}).get("version") or 0) if ok else 0,
                sentinels=_sentinels(a.body) if ok else (),
            )

        jobs = [
            bulk(s, sorted(keys)[i : i + 1000])
            for s, keys in by_scope.items()
            for i in range(0, len(keys), 1000)
        ]
        # One document of each namespace in turn: each namespace's read rate has a limit.
        by_namespace: dict[tuple[str, str], list[str]] = defaultdict(list)
        for org, ns, uri in sorted(docs):
            by_namespace[(org, ns)].append(uri)
        turns = itertools.zip_longest(*([(*n, u) for u in us] for n, us in by_namespace.items()))
        jobs += [doc(*d) for turn in turns for d in turn if d is not None]
        await asyncio.gather(*jobs)
        return memory, documents

    async def _retry(self, call: Callable[[], Awaitable[Answer]]) -> Answer:
        """A read the run cannot go on without, sent again for RESEND_S while the servers refuse
        it for now, such as for its rate, or fail; the last answer. One whose caller is refused,
        or that no server answered by then, says nothing of what it asked for, so it raises."""
        end = time.monotonic() + RESEND_S
        a = await call()
        while (a.refused_for_now or a.status >= 500) and time.monotonic() <= end:
            await asyncio.sleep(2.0)
            a = await call()
        if a.refused_for_now or a.status in (401, 403) or a.status >= 500:
            raise RuntimeError(f"a read was not answered: {a}")
        return a

    async def visibility(self, faults: Iterable[float], deleted: set[str]) -> list[str]:
        """Search visibility, sampled: 1,000 seeded keys and up to 1,000 writes acknowledged
        within 60 s of a fault's start or heal, each found by a keyed search within 60 s. A
        write answered `pending` has longer, by the time the embedding worker takes to reach
        it (its orphan scan, or the fill of a revision's stub once its hold ends), since a
        fault can lose the step that stores its search document."""
        by_ident: dict[Ident, list[Write]] = defaultdict(list)
        for w in self.ledger.writes:
            if w.op in oracle.MEMORY_WRITES:
                by_ident[w.ident()].append(w)
        live = []
        for ws in by_ident.values():
            acks = [w for w in ws if w.acknowledged()]
            if not acks:
                continue
            w = max(acks, key=oracle.order)
            # A later write whose outcome or version is not known may hold the key instead.
            if oracle.open_after(ws, w):
                continue
            if (
                w.op == "memory.set"
                and w.org not in deleted
                and w.stored_at_key()
                and w.sentinel
                and not any(e.covers(w) or e.overlaps(w) for e in self.ledger.erasures)
            ):
                live.append(w)
        rng = random.Random(self.seed)
        sample = rng.sample(live, min(1000, len(live)))
        marks = list(faults)
        near = [
            w for w in live if any(abs(w.answered - t) <= 60 for t in marks) and w not in sample
        ][:1000]
        gate = asyncio.Semaphore(32)
        missed: list[str] = []

        async def find(w: Write) -> None:
            body = {"org": w.org, "namespace": w.namespace, "query": w.sentinel, "top_k": 10}
            bound = 60
            if w.verdict == "pending":
                bound += schedule.ORPHAN_GRACE_S + schedule.ORPHAN_SCAN_S
            # A search refused, or waiting for its turn, says nothing of the row: the bound
            # runs from the first answered search to one answered past it, and searches
            # refused one after another have a bound of their own.
            end = refused_until = math.inf
            while True:
                async with gate:  # for the call alone: a row not found yet holds no turn
                    refused_until = min(refused_until, time.monotonic() + RESEND_S)
                    a = await self.client.call(self.url("A"), "memory.search", body, org=w.org)
                if any(w.sentinel in _sentinels(r) for r in _results(a.body)):
                    return
                now = time.monotonic()
                if 200 <= a.status < 300:
                    if now >= end:
                        what = f"not found by search in {bound} s"
                        break
                    end, refused_until = min(end, now + bound), math.inf
                elif now >= refused_until:
                    what = f"searches refused for {RESEND_S:.0f} s: {a}"
                    break
                await asyncio.sleep(5.0)
            missed.append(f"request {w.id} ({w.org}/{w.namespace}/{w.key}) {what}")

        await asyncio.gather(*(find(w) for w in sample + near))
        return missed
