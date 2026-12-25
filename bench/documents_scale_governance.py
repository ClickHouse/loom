"""The class run's failover, labelled-share and governance legs: each runs beside the load
mix at the class's size and keeps one row with its verdict, which the class-admission
report reads.

- `failover` (`--shape-file`): on every replica shape, one Loom server, one source worker,
  one ClickHouse replica and then one zone are stopped in turn while probes and writes
  run; reads come back within the knowledge targets within `RECOVERY_S`, nothing
  acknowledged is lost, sync resumes from its watermark and every bot read keeps its
  records. On the asynchronous shapes a token revocation and a confirmed grant to `public`
  race a zone loss `TRIALS` times and must read consistently after it. With one replica
  stopped, required read receipts commit (shared and three-zone shapes) or refuse the read
  (two replicas), and on two replicas the restrictive changes commit and reach the
  governance journal within `JOURNAL_LAND_S`.
- `labelled`: derived-shadow rows at 10% and then 50% of each target, copied from the
  target's own rows with label sets the bench writes; the knowledge reads keep their
  targets, a read inside a run costs at most `RUN_READ_ADDED_P95_MS` more at p95, and the
  vector status and report list the shadows. Then a grant to everyone behind 100 targets'
  rows is revoked, once with each target on a graph and once on the compressed scan: the
  reads keep their targets, a holder's statements carry no removal condition, no row
  moves and no write fails.
- `governance` (`--plan-rates`; runs last, since it erases the largest collection):
  92 days of audit and receipt history at the planned rates, a user, a person with items
  in hundreds of namespaces and derived rows of every kind, then a user erasure, the
  person's erasure (identifier search, org-wide previews under the shipped caps, changes
  between preview and confirmation, exports), a second person's erasure past a refused
  confirmation, and the largest collection's export and erasure; every one reaches
  residue 0 within `ERASURE_DEADLINE_S`. Then a user export, the compliance pack, the
  audit verifier's lag and the chain verification.

Verdicts. A leg is `withheld` when a precondition or its shape file refuses it,
`unresolved` when the load mix beside one of its parts did not keep its rate, `fail` on
any miss and `pass` otherwise (`leg_verdict`). A changed setting is put back in a
`finally` with `expected`, so a crashed leg leaves at most one stale override, which the
next run's `expected` refuses.

Requests send `X-Request-Id: class-<leg>-<step>-<n>`, so a statement's `query_id` is the
request id, a colon and more, and every direct statement sets `log_comment`
`class:<leg>:<step>`. Each part saves the leg's row as it goes.

Stopping and starting a component runs only the shape file's argv, with no shell; a start
that fails fails the leg rather than leaving a replica down.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import MISSING, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, get_args

import httpx

from bench import documents_scale as ds
from bench import documents_scale_class as dsc
from bench import documents_scale_load as dsl
from bench import erasure_compliance
from bench._gate import Verdict
from bench.agent_arms import McpSession
from bench.scale_load import (
    _free_gb,
    _pct,
    _pg_run,
    _save,
    ch_kwargs,
    flush_logs,
    open_loop_at,
    schedule,
)
from server.core import governance_journal_store as journal_store
from server.core.naming import shadow_of
from server.core.set_ids import set_id
from server.erasure.app.speaker_preview import MAX_DECISIONS_LISTED
from server.erasure.domain.speaker_match import QUOTE_RUN
from server.knowledge.domain.legal_holds import parse_hold_label
from server.memory.domain.labels import run_key
from server.observability.audit import audit_row

RECOVERY_S: Final = 300  # reads are back within the knowledge targets 5 minutes after a stop
JOURNAL_LAND_S: Final = 60  # a restrictive change's journal record lands within a minute
ERASURE_DEADLINE_S: Final = 86_400
RUN_READ_ADDED_P95_MS: Final = 20.0  # what recording a run's reads may add to a read's p95
TRIALS: Final = 3  # zone-loss trials on each asynchronous shape
WINDOW_S: Final = 300  # an erasure's reads are judged per 5-minute window
PERSON_ITEMS_ONE_NS: Final = 10_000
PERSON_NAMESPACES: Final = 600
PERSON_ITEMS_EACH_NS: Final = 5
PERSON_SHARED_SHARE: Final = 0.6  # the person's items in threads with another author
PERSON_DERIVED_ROWS: Final = 10_000  # derived rows of each kind that record a person's item
DERIVED_NAMESPACES: Final = 100
NAMES_SHARE: Final = 0.5  # at least half name the person only, the rest quote them
REVISED_ITEMS: Final = 100  # revised by other authors outside the person's passages
REVISED_DERIVED_OUTSIDE: Final = 50  # quoting rows revised outside the quote: still erased
REVISED_DERIVED_CLEARED: Final = 50  # quoting rows revised to hold none of it: kept, scrubbed
REMOVED_MESSAGES: Final = 100  # previewed messages removed by retention and upstream deletion
QUOTES_ONLY_REMOVED: Final = 100  # quoting rows that quote only removed messages
DERIVED_ONE_KIND_ONE_NS: Final = 1_000  # past the listing cap, counted in derived_more
DOCS_LISTED_CAP: Final = 1_000  # the shipped caps the previews run under
DERIVED_LISTED_CAP: Final = MAX_DECISIONS_LISTED  # imported, so the bench follows the cap
ADDED_ROWS_ONE_NS: Final = 1_000  # memories naming the person that only the search finds
PREVIEW_DEADLINE_S: Final = 3_600  # a passing earlier run's lower time is the bound instead
SEARCH_DEADLINE_S: Final = 3_600
EDITED_DESCRIPTIONS: Final = 20  # the second person's items a bot edits between the calls
EXPORT_SECTION_FACTOR: Final = 10  # the user export's ledger rows, in section limits
PACK_DAYS: Final = 92
RATE_SLACK: Final = 1.1  # the measured rate may pass the planned seed rate by 10%
# None of these is a setting: each is the acceptance figure or a shipped constant.

ACTION_TIMEOUT_S: Final = 600
CATCH_UP_POLL_S: Final = 5.0
CATCH_UP_S: Final = 900.0
LEAD_S: Final = 60.0  # probes before a stop
DOWN_S: Final = 120.0  # how long a stopped component stays down
RECOVERY_WINDOW_S: Final = 30.0
KNOWLEDGE_P95_MS: Final = 1_500.0  # the knowledge leg's read targets
KNOWLEDGE_P99_MS: Final = 3_000.0
PROBE_RATE: Final = 2.0  # probe searches and writes a second beside a stop
PAIRED_CALLS: Final = 500  # each side of the run-read cost, interleaved at 1 a second
REPORT_SAMPLE: Final = 20
REPORT_SHARE_SETTING: Final = "vector_method_report_share"
REPORT_SHARE: Final = 0.01  # low enough that the report lists every scope
REVOKE_TARGETS: Final = 100
REVOKE_SHARE: Final = 0.1  # of the largest collection, spread over the targets' shadows
SAMPLE_WRITES: Final = 100
HOLDER_SEARCHES: Final = 200
FILTERED_RISE: Final = 0.9  # of the predicate searches sent, left for the report's window
LABEL_INPUTS: Final = 8
LABEL_SETS: Final = 16
DISK_SLACK: Final = 1.2
EXPORT_CAP_SETTING: Final = "compliance_export_max_bytes"
EXPORT_CAP_DEFAULT: Final = 2_147_483_648
ORG_PREVIEW_SETTING: Final = "erasure_preview_org_max_namespaces"
RECEIPTS_SETTING: Final = "audit_reads_required"
VERIFIER_INTERVAL_SETTING: Final = "audit_verifier_interval_seconds"
IDLE_NAMESPACES: Final = 50
STATUS_POLL_S: Final = 60.0
VERIFY_OPEN_S: Final = 14_400  # the alert on a verification left open
VERIFY_OPEN_FOR_S: Final = 1_800
AUDIT_TEMPLATES: Final = 1_000
AUDIT_BATCH: Final = 100_000
SEED_RATE: Final = 100.0  # the user export's ledger calls a second
RESTRICTED_NAMESPACES: Final = 5
SECTION_LIMIT: Final = 10_000  # erasure.export's default `section_limit`
UNAVAILABLE: Final = "read_receipts_unavailable"
REPLICA_REFUSALS: Final = ("TOO_FEW_LIVE_REPLICAS", "Code: 285")

LegName = Literal["failover", "labelled", "governance"]
LEG_NAMES: Final[tuple[LegName, ...]] = get_args(LegName)
ShapeKind = Literal["shared", "three_zone", "two_replica"]
Authority = Literal["clickhouse", "postgres"]
Argv = tuple[str, ...]
ACTIONS: Final = ("stop", "start")
Row = dict[str, Any]


class ShapeRefused(ValueError):
    """The shape file is missing, unreadable or does not describe its shape."""


class Halt(Exception):
    """A part that cannot go on: its message is the leg's miss and the leg stops."""


# --- verdicts -----------------------------------------------------------------------------


def leg_verdict(withheld: str, unresolved: Sequence[str], misses: Sequence[str]) -> Verdict:
    """The leg's verdict: withheld before unresolved before fail before pass."""
    if withheld:
        return "withheld"
    if unresolved:
        return "unresolved"
    return "fail" if misses else "pass"


@dataclass
class Leg:
    """One leg's row as it is measured: its misses, why it is unresolved or withheld, and
    its figures, saved into the run's report after every part."""

    name: LegName
    run: dsc.ClassRun
    withheld: str = ""
    misses: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    measured: dict[str, Any] = field(default_factory=dict)

    def miss(self, what: str) -> None:
        self.misses.append(what)
        print(f"{self.name} MISS {what}", flush=True)

    def check(self, part: str, misses: Iterable[str]) -> None:
        for m in misses:
            self.miss(f"{part}: {m}")

    def keep(self, path: str, value: Any) -> None:
        """`value` at `path` (dotted) of the measured figures, then the row saved."""
        *parents, last = path.split(".")
        at = self.measured
        for p in parents:
            at = at.setdefault(p, {})
        at[last] = value
        self.save()

    def row(self) -> Row:
        verdict = leg_verdict(self.withheld, self.unresolved, self.misses)
        reason = (
            self.withheld
            or "; ".join(self.unresolved)
            or "; ".join(self.misses)
            or "every check holds"
        )
        return {
            "verdict": verdict,
            "reason": reason,
            "misses": list(self.misses),
            "withheld": self.withheld or None,
            "unresolved": list(self.unresolved),
            "measured": self.measured,
        }

    def save(self) -> None:
        self.run.result.setdefault("legs", {}).setdefault(self.name, {})["leg"] = self.row()
        if self.run.out:
            _save(self.run.out, self.run.result)


def request_id(leg: str, step: str, n: int | str = 0) -> str:
    return f"class-{leg}-{step}-{n}"


def comment(leg: str, step: str) -> dict[str, str]:
    """The settings of a direct statement, so its reads are found in the query log."""
    return {"log_comment": f"class:{leg}:{step}"}


def progress(leg: str, step: str, figure: Any) -> None:
    print(f"{leg} {step}: {figure}", flush=True)


# --- the shape file -----------------------------------------------------------------------


@dataclass(frozen=True)
class Node:
    """A Loom server (`url` set) or a source worker, by the name its actions take."""

    name: str
    zone: str
    url: str = ""


@dataclass(frozen=True)
class Replica:
    """A ClickHouse replica: `http` is its own URL with credentials, for reads that must
    reach it and no other; `keeper` the Keeper node on its host ('' for none)."""

    name: str
    zone: str
    http: str
    keeper: str = ""


@dataclass(frozen=True)
class Shape:
    """A deployment shape: its servers, workers, replicas and Keeper nodes by zone, and
    the argv that stops and starts each of them (`actions`, keyed by name or
    `zone:<zone>`). The action of a replica with a Keeper node on its host stops both."""

    name: str
    kind: ShapeKind
    authority: Authority
    servers: tuple[Node, ...]
    source_workers: tuple[Node, ...]
    replicas: tuple[Replica, ...]
    keepers: tuple[tuple[str, str], ...]  # (name, zone)
    actions: Mapping[str, Mapping[str, Argv]]

    @property
    def nodes(self) -> list[Node | Replica]:
        return [*self.servers, *self.source_workers, *self.replicas]

    @property
    def zones(self) -> list[str]:
        seen = [n.zone for n in self.nodes]
        return list(dict.fromkeys([*seen, *(z for _n, z in self.keepers)]))

    def check(self) -> None:
        """ShapeRefused, naming the field, unless the shape is what its kind says and
        every component and zone can be stopped and started."""
        if self.kind not in get_args(ShapeKind):
            raise ShapeRefused(f"kind: one of {', '.join(get_args(ShapeKind))}")
        if self.authority not in get_args(Authority):
            raise ShapeRefused(f"authority: one of {', '.join(get_args(Authority))}")
        if not self.servers or not all(s.url for s in self.servers):
            raise ShapeRefused("servers: at least one, each with its url")
        if not self.source_workers:
            raise ShapeRefused("source_workers: at least one")
        zones_of = Counter(r.zone for r in self.replicas)
        keeper_zones = Counter(z for _n, z in self.keepers)
        if self.kind == "shared" and len(self.replicas) < 2:
            raise ShapeRefused("replicas: a shared shape has at least 2")
        if self.kind == "three_zone" and (
            len(self.replicas) != 3
            or len(zones_of) != 3
            or any(keeper_zones[z] != 1 for z in zones_of)
            or len(self.keepers) != 3
        ):
            raise ShapeRefused(
                "replicas, keepers: a three-zone shape has 3 replicas in 3 zones and one "
                "Keeper node in each"
            )
        if self.kind == "two_replica" and (
            len(self.replicas) != 2
            or len(self.keepers) != 3
            or not any(z not in zones_of for _n, z in self.keepers)
        ):
            raise ShapeRefused(
                "replicas, keepers: a two-replica shape has 2 replicas and 3 Keeper nodes, "
                "one in a zone that holds no replica"
            )
        names = [n.name for n in self.nodes]
        names += [n for n, _z in self.keepers]
        for key in [*names, *(f"zone:{z}" for z in self.zones)]:
            have = self.actions.get(key, {})
            lacking = [a for a in ACTIONS if not have.get(a)]
            if lacking:
                raise ShapeRefused(f"actions.{key}: no {' or '.join(lacking)} argv")

    def server_outside(self, zone: str) -> Node:
        for s in self.servers:
            if s.zone != zone:
                return s
        raise Halt(f"no Loom server runs outside zone {zone}")

    def replica_outside(self, zone: str) -> Replica:
        for r in self.replicas:
            if r.zone != zone:
                return r
        raise Halt(f"no replica runs outside zone {zone}")


def _strict(data: Any, cls: type, where: str) -> dict[str, Any]:
    """`data` as the keyword arguments of `cls`; ShapeRefused for an unknown or missing
    key, so a misspelt field never falls back to a default."""
    if not isinstance(data, dict):
        raise ShapeRefused(f"{where}: an object")
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ShapeRefused(f"{where}: unknown key {', '.join(unknown)}")
    required = {
        f.name for f in fields(cls) if f.default is MISSING and f.default_factory is MISSING
    }
    missing = sorted(required - set(data))
    if missing:
        raise ShapeRefused(f"{where}: missing {', '.join(missing)}")
    return dict(data)


def parse_shape(data: Any) -> Shape:
    """The shape a shape file holds, checked."""
    top = _strict(data, Shape, "shape")
    try:
        actions = {
            str(key): {str(a): tuple(str(x) for x in argv) for a, argv in pair.items()}
            for key, pair in top["actions"].items()
        }
        unknown = sorted({a for pair in actions.values() for a in pair} - set(ACTIONS))
        if unknown:
            raise ShapeRefused(f"actions: unknown action {', '.join(unknown)}")
        shape = Shape(
            name=str(top["name"]),
            kind=top["kind"],
            authority=top["authority"],
            servers=tuple(Node(**_strict(n, Node, "servers[]")) for n in top["servers"]),
            source_workers=tuple(
                Node(**_strict(n, Node, "source_workers[]")) for n in top["source_workers"]
            ),
            replicas=tuple(Replica(**_strict(r, Replica, "replicas[]")) for r in top["replicas"]),
            keepers=tuple((str(n), str(z)) for n, z in top["keepers"]),
            actions=actions,
        )
    except (AttributeError, TypeError, ValueError) as e:
        if isinstance(e, ShapeRefused):
            raise
        raise ShapeRefused(f"shape: {e}") from e
    shape.check()
    return shape


def read_shape(path: Path | None) -> Shape:
    if path is None:
        raise ShapeRefused("no shape file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ShapeRefused(f"{path}: {e}") from e
    return parse_shape(data)


def run_action(argv: Argv) -> None:
    """One stop or start argv, without a shell; a non-zero exit or a hang raises."""
    subprocess.run(argv, check=True, timeout=ACTION_TIMEOUT_S)


def act(shape: Shape, key: str, action: str) -> float:
    run_action(shape.actions[key][action])
    return time.time()


@contextmanager
def stopped(shape: Shape, key: str) -> Iterator[float]:
    """`key` stopped for the block (its stop time yielded), started again after it."""
    at = act(shape, key, "stop")
    try:
        yield at
    finally:
        act(shape, key, "start")


# --- replicas -----------------------------------------------------------------------------


CATCH_UP_SQL: Final = (
    "SELECT max(absolute_delay), sum(queue_size) FROM system.replicas "
    "WHERE database = currentDatabase()"
)


def replica_query(
    replica: Replica,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
) -> list[list[Any]]:
    """`sql` on `replica` alone, through its own URL: its rows."""
    query: dict[str, Any] = {"database": "loom", "default_format": "JSONCompact"}
    for k, v in (params or {}).items():
        query[f"param_{k}"] = json.dumps(v) if isinstance(v, list | dict) else str(v)
    query.update({k: str(v) for k, v in (settings or {}).items()})
    r = httpx.post(replica.http, params=query, content=sql.encode(), timeout=120)
    r.raise_for_status()
    return list(r.json()["data"])


def sequential(leg: str, step: str) -> dict[str, Any]:
    """The settings of a read that must see every write the replica acknowledged."""
    return {"select_sequential_consistency": 1, **comment(leg, step)}


def caught_up(readings: Iterable[Sequence[Any]]) -> bool:
    """Whether every replica's (largest delay, queue) reads (0, 0)."""
    return all(int(d or 0) == 0 and int(q or 0) == 0 for d, q in readings)


def wait_caught_up(shape: Shape) -> float:
    """Seconds until every replica has caught up; Halt past `CATCH_UP_S`."""
    t0 = time.monotonic()
    while True:
        try:
            readings = [replica_query(r, CATCH_UP_SQL)[0] for r in shape.replicas]
        except httpx.HTTPError:
            readings = [[1, 1]]
        if caught_up(readings):
            return round(time.monotonic() - t0, 1)
        if time.monotonic() - t0 > CATCH_UP_S:
            raise Halt(f"the replicas did not catch up within {CATCH_UP_S:.0f} s")
        time.sleep(CATCH_UP_POLL_S)


# --- calls --------------------------------------------------------------------------------


class Api:
    """Calls to one server under one bearer token, each with its request id."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 600) -> None:
        self.http = httpx.Client(
            base_url=base_url, timeout=timeout, headers={"Authorization": f"Bearer {token}"}
        )

    def post(self, op: str, body: Mapping[str, Any], rid: str = "") -> httpx.Response:
        headers = {"X-Request-Id": rid} if rid else {}
        path = op if op.startswith("/") else f"/v1/{op}"
        return self.http.post(path, json=dict(body), headers=headers)

    def ok(self, op: str, body: Mapping[str, Any], rid: str = "") -> dict[str, Any]:
        r = self.post(op, body, rid)
        if r.status_code != 200:
            raise Halt(f"{op} answered {r.status_code}: {r.text[:200]}")
        return dict(r.json())

    def close(self) -> None:
        self.http.close()


def token_of(headers: Mapping[str, str]) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


def admin_api(run: dsc.ClassRun, base_url: str = "") -> Api:
    return Api(base_url or run.base_url, token_of(run.admin))


def class_api(run: dsc.ClassRun, consumer: str, base_url: str = "") -> Api:
    """The load test's token of one consumer class."""
    load = need_load(run)
    return Api(base_url or run.base_url, token_of(load.headers[consumer]))


def need_load(run: dsc.ClassRun) -> dsl.LoadRun:
    if run.load is None:
        raise dsc.NotBuilt("the leg runs beside the load mix, which needs the load test's tokens")
    return run.load


def mint_token(subject: str, namespaces: Sequence[str], role: str = "viewer") -> str:
    """A token for a fresh subject of the bench org, minted with the deployment's key."""
    return (
        subprocess.check_output(
            [
                sys.executable,
                "-m",
                "server.cli",
                "mint-token",
                "--org",
                ds.ORG,
                "--subject",
                subject,
                "--namespaces",
                ",".join(namespaces),
                "--roles",
                role,
                "--ttl-days",
                "1",
            ],
            text=True,
            timeout=ACTION_TIMEOUT_S,
        )
        .strip()
        .splitlines()[-1]
    )


def jti_of(token: str) -> str:
    """A JWT's `jti` claim, read without checking its signature."""
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return str(claims.get("jti") or "")


def revoke(base_url: str, token: str) -> httpx.Response:
    """The token's revocation, as `loom logout` sends it."""
    with httpx.Client(base_url=base_url, timeout=60) as c:
        return c.post("/oauth/revoke", data={"token": token, "client_id": "loom-cli"})


def server_version(base_url: str) -> str:
    try:
        r = httpx.get(f"{base_url.rstrip('/')}/v1/health", timeout=30)
        return str(r.json().get("version") or r.json().get("build") or "")
    except (httpx.HTTPError, ValueError):
        return ""


def search_body(namespace: str, query: str, **extra: Any) -> dict[str, Any]:
    return {"org": ds.ORG, "namespace": namespace, "query": query, "top_k": 10, **extra}


def hits(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list(answer.get("results") or answer.get("hits") or [])


# --- the load mix beside a part -----------------------------------------------------------


@dataclass
class Window:
    """The load mix over one part: its report, why it is no evidence ('' when it is),
    and the knowledge reads that missed their targets."""

    name: str
    report: dict[str, Any]

    @property
    def invalid(self) -> str:
        verdict = self.report.get("verdict") or {}
        if verdict.get("verdict") != "withheld":
            return ""
        reasons = "; ".join(verdict.get("reasons") or [])
        return f"{self.name}: the mix did not keep its rate ({reasons})"

    @property
    def knowledge_misses(self) -> list[str]:
        return knowledge_leg_misses(self.report)

    def record(self) -> dict[str, Any]:
        return {
            "verdict": (self.report.get("verdict") or {}).get("verdict"),
            "invalid": self.invalid,
            "knowledge_misses": self.knowledge_misses,
            "rows": {k: v.get("verdict") for k, v in (self.report.get("rows") or {}).items()},
        }


def knowledge_leg_misses(report: Mapping[str, Any]) -> list[str]:
    """The mix's knowledge reads that failed their latency or error targets."""
    out = []
    for name, entry in (report.get("entries") or {}).items():
        mixed = dsl.MIX_BY_NAME.get(name)
        if mixed is not None and mixed.group == "search" and entry.get("verdict") == "fail":
            out.append(f"{name}: {entry.get('reason')}")
    return out


def beside_mix[T](
    run: dsc.ClassRun, name: str, seconds: float, extra: Callable[[], Awaitable[T]]
) -> tuple[Window, T]:
    """`extra` beside the load mix for `seconds`. The mix reads only the load test's own
    namespaces, which no leg writes to or erases."""
    load = need_load(run)
    report, got = asyncio.run(dsl.run_mix(load, dsc.mix_plan(run, seconds), run.mirrored, extra))
    return Window(name, report), got


def judge_window(leg: Leg, window: Window, *, knowledge: bool = True) -> None:
    leg.keep(f"windows.{window.name}", window.record())
    if window.invalid:
        leg.unresolved.append(window.invalid)
    elif knowledge:
        leg.check(window.name, window.knowledge_misses)


# --- probes beside a stop -----------------------------------------------------------------


@dataclass
class Probe:
    """One probe read: when it was sent (seconds since the epoch), how long it took, the
    status of its first try and of its retry (None: not retried), and its request id."""

    at: float
    ms: float
    status: int
    retry: int | None
    rid: str

    @property
    def failed(self) -> bool:
        return self.status != 200

    @property
    def lost(self) -> bool:
        """Failed beyond its one retry."""
        return self.failed and self.retry != 200


def failed_beyond_retry(probes: Iterable[Probe]) -> int:
    return sum(p.lost for p in probes)


def recovery_s(probes: Sequence[Probe], stop_at: float) -> float | None:
    """Seconds from `stop_at` to the start of the first 30-second window after it whose
    probes all answered within the knowledge targets at p95 and p99; None for none."""
    after = sorted((p for p in probes if p.at >= stop_at), key=lambda p: p.at)
    for i, first in enumerate(after):
        inside = [p for p in after[i:] if p.at < first.at + RECOVERY_WINDOW_S]
        if inside[-1].at - first.at < RECOVERY_WINDOW_S * 0.8:
            break
        ms = [p.ms for p in inside]
        if (
            not any(p.lost for p in inside)
            and _pct(ms, 0.95) <= KNOWLEDGE_P95_MS
            and _pct(ms, 0.99) <= KNOWLEDGE_P99_MS
        ):
            return round(first.at - stop_at, 1)
    return None


def recovery_miss(probes: Sequence[Probe], stop_at: float) -> str:
    got = recovery_s(probes, stop_at)
    if got is None or got > RECOVERY_S:
        return f"reads were not back within the knowledge targets {RECOVERY_S} s after the stop"
    return ""


def lost_writes(acknowledged: Sequence[str], read_back: Mapping[str, bool]) -> list[str]:
    """The acknowledged memories a read by id no longer finds."""
    return [m for m in acknowledged if not read_back.get(m)]


def sync_miss(before: Mapping[str, str], after: Mapping[str, str]) -> str:
    """'' when sync resumed from its watermark: progress moved, no full pass ran."""
    if after.get("last_full_at") != before.get("last_full_at"):
        return "sync started over with a full pass instead of resuming from its watermark"
    if not after.get("last_synced_at") or after.get("last_synced_at") == before.get(
        "last_synced_at"
    ):
        return "sync did not resume after the worker came back"
    return ""


def unrecorded(served: Iterable[str], receipts: Mapping[str, int]) -> list[str]:
    """The served request ids with no read receipt."""
    return [rid for rid in served if receipts.get(rid, 0) < 1]


@dataclass
class Stream:
    """What the probes and writes beside a stop did."""

    probes: list[Probe] = field(default_factory=list)
    acknowledged: list[str] = field(default_factory=list)
    stop_at: float = 0.0


async def probe_and_stop(
    run: dsc.ClassRun, shape: Shape, key: str, run_id: str, *, step: str
) -> Stream:
    """Bot searches (each retried once) inside a run and memory writes at `PROBE_RATE`,
    from `LEAD_S` before the stop of `key` to `RECOVERY_S` and a window after it; the
    component is down for `DOWN_S`."""
    load = need_load(run)
    got = Stream()
    span = LEAD_S + RECOVERY_S + RECOVERY_WINDOW_S * 2
    times = schedule([(span, PROBE_RATE)])
    query = ds.query_text(load.docs.rng)
    async with httpx.AsyncClient(
        base_url=run.base_url, timeout=dsl.REQUEST_TIMEOUT_S, headers=load.headers["bot"]
    ) as http:

        async def one(i: int) -> None:
            rid = request_id("failover", step, i)
            body = search_body(ds.NS_A, query, run_id=run_id)
            at, t = time.time(), time.perf_counter()
            status = await _status(http, "/v1/search.query", body, rid)
            ms = (time.perf_counter() - t) * 1000
            retry = None if status == 200 else await _status(http, "/v1/search.query", body, rid)
            got.probes.append(Probe(at, ms, status, retry, rid))
            write = {
                "org": ds.ORG,
                "namespace": ds.NS_BACKFILL,
                "agent": dsc.AGENT,
                "memory_key": f"failover/{step}/{i}",
                "value": f"probe write {i} of {step}",
            }
            r = await _post(http, "/v1/memory.set", write, f"{rid}-w")
            if r is not None and r.status_code == 200 and r.json().get("memory_id"):
                got.acknowledged.append(str(r.json()["memory_id"]))

        async def stop_later() -> None:
            await asyncio.sleep(LEAD_S)
            got.stop_at = await asyncio.to_thread(act, shape, key, "stop")
            try:
                await asyncio.sleep(DOWN_S)
            finally:
                await asyncio.to_thread(act, shape, key, "start")

        await asyncio.gather(open_loop_at(times, dsc.MAX_IN_FLIGHT, one, span_s=span), stop_later())
    return got


async def _post(
    http: httpx.AsyncClient, path: str, body: Mapping[str, Any], rid: str
) -> httpx.Response | None:
    try:
        return await http.post(path, json=dict(body), headers={"X-Request-Id": rid})
    except httpx.HTTPError:
        return None


async def _status(http: httpx.AsyncClient, path: str, body: Mapping[str, Any], rid: str) -> int:
    r = await _post(http, path, body, rid)
    return 0 if r is None else r.status_code


# --- read records -------------------------------------------------------------------------


RECEIPT_TABLES: Final = ("read_receipts", "read_receipts_private")


def receipt_counts(
    ch: Any, rids: Sequence[str], *, leg: str, step: str, replica: Replica | None = None
) -> dict[str, int]:
    """Read receipts per request id over both receipt tables, read with sequential
    consistency from `replica` when given."""
    if not rids:
        return {}
    out: Counter[str] = Counter()
    for table in RECEIPT_TABLES:
        sql = (
            f"SELECT request_id, count() FROM loom.{table} "
            "WHERE request_id IN {ids:Array(String)} GROUP BY request_id"
        )
        if replica is None:
            rows = ch.query(
                sql, parameters={"ids": list(rids)}, settings=comment(leg, step)
            ).result_rows
        else:
            rows = replica_query(replica, sql, {"ids": list(rids)}, settings=sequential(leg, step))
        out.update({str(r): int(n) for r, n in rows})
    return dict(out)


def run_read_rows(run: dsc.ClassRun, authority: Authority, run_id: str) -> int:
    """The rows recording a run's reads, in the store the memory authority keeps them."""
    key = run_key(run_id)
    if authority == "postgres":

        async def count(pg: Any) -> int:
            return int(
                await pg.fetchval(
                    "SELECT count(*) FROM run_reads WHERE org = $1 AND run_key = $2", ds.ORG, key
                )
            )

        return _pg_run(run.env, count)
    return int(
        run.ch.query(
            "SELECT count() FROM loom.run_reads WHERE org = {org:String} AND run_key = {k:String}",
            parameters={"org": ds.ORG, "k": key},
            settings=comment("failover", "run-reads"),
        ).result_rows[0][0]
    )


def begin_run(api: Api, namespace: str, goal: str, rid: str) -> str:
    answer = api.ok(
        "run.begin",
        {"org": ds.ORG, "namespace": namespace, "agent": dsc.AGENT, "goal": goal},
        rid,
    )
    return str(answer["run_id"])


# --- the failover leg ---------------------------------------------------------------------


def source_states(api: Api) -> dict[str, dict[str, str]]:
    """Each of the bench org's synced sources: its last sync and last full pass."""
    answer = api.ok("knowledge.source.list_org", {"org": ds.ORG})
    rows = answer.get("sources") or answer.get("rows") or []
    return {
        str(s.get("source_id") or s.get("name")): {
            "last_synced_at": str(s.get("last_synced_at") or ""),
            "last_full_at": str(s.get("last_full_at") or ""),
        }
        for s in rows
        if s.get("last_synced_at")
    }


def kill_misses(
    got: Stream,
    read_back: Mapping[str, bool],
    receipts: Mapping[str, int],
    run_reads: int,
) -> list[str]:
    """What one component's stop broke: a read failed beyond its retry, reads late back
    within the targets, an acknowledged write lost, a served bot read without its receipt,
    or the run's reads not recorded."""
    misses = []
    if lost := failed_beyond_retry(got.probes):
        misses.append(f"{lost} reads failed beyond their retry")
    if why := recovery_miss(got.probes, got.stop_at):
        misses.append(why)
    if gone := lost_writes(got.acknowledged, read_back):
        misses.append(f"{len(gone)} acknowledged writes were lost")
    served = [p.rid for p in got.probes if p.status == 200 or p.retry == 200]
    if missing := unrecorded(served, receipts):
        misses.append(f"{len(missing)} served bot reads have no read receipt")
    if run_reads < 1:
        misses.append("the run's reads were not recorded")
    return misses


def stops(leg: Leg, shape: Shape) -> None:
    """One Loom server, one source worker, one replica, then one zone, each stopped
    beside the mix while probe reads run inside a run and probe writes run beside them."""
    run = leg.run
    api, bot = admin_api(run), class_api(run, "bot")
    workers = {w.name for w in shape.source_workers}
    try:
        for component in (
            shape.servers[0].name,
            shape.source_workers[0].name,
            shape.replicas[0].name,
            f"zone:{shape.replicas[0].zone}",
        ):
            step = "stop-" + re.sub(r"[^a-z0-9]+", "-", component.lower())
            goal = f"probe reads beside {step}"
            run_id = begin_run(bot, ds.NS_A, goal, request_id("failover", step, "run"))
            before = source_states(api) if component in workers else {}

            async def stream(c: str = component, s: str = step, r: str = run_id) -> Stream:
                return await probe_and_stop(run, shape, c, r, step=s)

            window, got = beside_mix(run, step, LEAD_S + RECOVERY_S + RECOVERY_WINDOW_S * 2, stream)
            judge_window(leg, window, knowledge=False)
            caught = wait_caught_up(shape)
            read_back = {
                m: api.post("memory.get_by_id", {"org": ds.ORG, "memory_id": m}).status_code == 200
                for m in got.acknowledged
            }
            served = [p.rid for p in got.probes if p.status == 200 or p.retry == 200]
            flush_logs(run.ch, log="query_log")
            receipts = receipt_counts(run.ch, served, leg="failover", step=step)
            misses = kill_misses(
                got, read_back, receipts, run_read_rows(run, shape.authority, run_id)
            )
            if component in workers:
                after = source_states(api)
                if not before:
                    leg.unresolved.append(f"{step}: no source syncs in the bench org")
                misses += [
                    f"source {sid}: {why}"
                    for sid, state in before.items()
                    if (why := sync_miss(state, after.get(sid, {})))
                ]
            leg.keep(
                f"stops.{component}",
                {
                    "probes": len(got.probes),
                    "failed_beyond_retry": failed_beyond_retry(got.probes),
                    "recovery_s": recovery_s(got.probes, got.stop_at),
                    "writes_acknowledged": len(got.acknowledged),
                    "writes_lost": len(lost_writes(got.acknowledged, read_back)),
                    "catch_up_s": caught,
                },
            )
            leg.check(step, misses)
    finally:
        api.close()
        bot.close()


def confirm_body(dry_body: Mapping[str, Any], dry_answer: Mapping[str, Any]) -> dict[str, Any]:
    """The confirm of a dry run of a grant to `public`: the same body, not a dry run, with
    the hash the dry run answered under `preview_sha256`."""
    digest = str((dry_answer.get("preview") or {}).get("preview_sha256") or "")
    body = {k: v for k, v in dry_body.items() if k != "dry_run"}
    return {**body, "preview_sha256": digest}


def grant_miss(answer: Mapping[str, Any]) -> str:
    """'' for a confirm that granted; a reply without `granted: true` (a dry run's answer)
    granted nothing."""
    return "" if answer.get("granted") is True else "public grant not applied"


def zone_loss_outcome(listed: bool, row: bool, outbox: bool, public_hit: bool) -> str:
    """'' for a consistent read after the zone loss: the grant listed with its row and its
    journal record (the public search may then find the collection), or none of the four;
    any other combination is half a grant."""
    if listed and row and outbox:
        return ""
    if not (listed or row or outbox or public_hit):
        return ""
    return (
        f"grant half-present (listed {listed}, row {row}, journal record {outbox}, "
        f"public hit {public_hit})"
    )


def zone_trial(leg: Leg, shape: Shape, n: int) -> dict[str, Any]:
    """A token revocation and a confirmed grant to `public`, then a zone lost at once,
    read through what survives."""
    run = leg.run
    step = f"zone-loss-{n}"
    zone = shape.replicas[0].zone
    collection = f"zone-loss-{uuid.uuid4().hex[:8]}"
    term = f"zoneterm{uuid.uuid4().hex[:12]}"
    api = admin_api(run)
    token = mint_token(f"bench-zone-{uuid.uuid4().hex[:8]}", [ds.NS_A])
    trial: dict[str, Any] = {"collection": collection}
    try:
        api.ok(
            "collection.create",
            {"org": ds.ORG, "namespace": collection, "title": f"Zone loss {n}"},
        )
        api.ok(
            "knowledge.add",
            {
                "org": ds.ORG,
                "namespace": collection,
                "source_uri": f"zone-loss/{term}",
                "title": term,
                "content": f"{term} is held only by this collection.",
            },
        )
        holder = Api(run.base_url, token)
        trial["token_read"] = holder.post(
            "knowledge.search", search_body(ds.NS_A, "status")
        ).status_code
        holder.close()
        trial["revoke"] = revoke(run.base_url, token).status_code
        dry = {
            "org": ds.ORG,
            "namespace": collection,
            "subject": "public",
            "role": "viewer",
            "dry_run": True,
        }
        dry_answer = api.ok("grants.create", dry, request_id("failover", step, "dry"))
        grant_rid = request_id("failover", step, "grant")
        confirmed = api.ok("grants.create", confirm_body(dry, dry_answer), grant_rid)
        replied = time.time()
        if why := grant_miss(confirmed):
            trial["miss"] = why
            return trial
        with stopped(shape, f"zone:{zone}") as stop_at:
            trial["grant_to_stop_ms"] = round((stop_at - replied) * 1000, 1)
            node = shape.server_outside(zone)
            replica = shape.replica_outside(zone)
            survivor = admin_api(run, node.url)
            revoked = Api(node.url, token)
            try:
                trial["token_after"] = revoked.post(
                    "knowledge.search", search_body(ds.NS_A, "status")
                ).status_code
                listing = survivor.ok("grants.list", {"org": ds.ORG, "namespace": collection})
                listed = any(
                    g.get("subject") == "public"
                    for g in listing.get("grants") or listing.get("rows") or []
                )
                found = survivor.ok(
                    "search.query",
                    {"org": ds.ORG, "query": term, "audience": "public", "top_k": 10},
                    request_id("failover", step, "public"),
                )
                public_hit = any(collection == h.get("namespace") for h in hits(found))
                row = replica_query(
                    replica,
                    "SELECT count() FROM loom.namespace_grants FINAL WHERE org = {org:String} "
                    "AND namespace = {ns:String} AND subject = 'public' AND status = 'active' "
                    "AND revoked_at IS NULL",
                    {"org": ds.ORG, "ns": collection},
                    settings=comment("failover", step),
                )[0][0]
                outbox = replica_query(
                    replica,
                    "SELECT count() FROM loom.governance_outbox WHERE change_id = {c:String}",
                    {"c": grant_rid},
                    settings=comment("failover", step),
                )[0][0]
            finally:
                survivor.close()
                revoked.close()
        trial.update(listed=listed, row=int(row) > 0, outbox=int(outbox) > 0, public_hit=public_hit)
        outcome = zone_loss_outcome(listed, int(row) > 0, int(outbox) > 0, public_hit)
        if trial["token_after"] == 200:
            outcome = "; ".join(filter(None, [outcome, "the revoked token was served"]))
        trial["miss"] = outcome
        trial["catch_up_s"] = wait_caught_up(shape)
        return trial
    finally:
        api.close()


def zone_loss(leg: Leg, shape: Shape) -> None:
    if shape.kind not in ("two_replica", "three_zone"):
        return
    for n in range(TRIALS):
        trial = zone_trial(leg, shape, n)
        leg.keep(f"zone_loss.{n}", trial)
        if trial.get("miss"):
            leg.miss(f"zone loss trial {n}: {trial['miss']}")


def receipts_miss(kind: ShapeKind, status: int, answer: Mapping[str, Any]) -> str:
    """'' when a read with one replica stopped answers as its shape must: served with a
    hit or citation where the shape keeps a quorum, refused `read_receipts_unavailable`
    with nothing read where it cannot."""
    said = json.dumps(answer)
    if kind == "two_replica":
        if status != 503 or UNAVAILABLE not in said:
            return f"answered {status}, not 503 {UNAVAILABLE}"
        if hits(answer) or answer.get("answer") or answer.get("items"):
            return "the refusal carries what was read"
        return ""
    if status != 200:
        return f"answered {status} with a replica stopped"
    if not (hits(answer) or answer.get("citations") or answer.get("content")):
        return "answered with no hit or citation"
    return ""


async def receipt_reads(run: dsc.ClassRun, step: str) -> list[tuple[str, str, int, dict[str, Any]]]:
    """A bot's search, a person's `loom_search` over MCP and an assistant question, each
    with its own request id: (kind, request id, status, answer)."""
    load = need_load(run)
    out: list[tuple[str, str, int, dict[str, Any]]] = []
    query = ds.query_text(load.docs.rng)
    async with httpx.AsyncClient(base_url=run.base_url, timeout=dsl.REQUEST_TIMEOUT_S) as http:
        rid = request_id("failover", step, "bot")
        r = await http.post(
            "/v1/search.query",
            json=search_body(ds.NS_A, query),
            headers={**load.headers["bot"], "X-Request-Id": rid},
        )
        out.append(("bot", rid, r.status_code, _json(r)))
        rid = request_id("failover", step, "person")
        session = McpSession(
            http,
            run.base_url,
            token_of(load.headers["mcp_user"]),
            name="bench",
            headers={"X-Request-Id": rid},
        )
        try:
            await session.open()
            got = await session.rpc(
                "tools/call", {"name": "loom_search", "arguments": {"query": query}}
            )
            status, answer = 200, dict(got.get("structuredContent") or got)
        except Exception as e:  # noqa: BLE001 — a refused MCP read is an outcome to judge
            status, answer = (503 if UNAVAILABLE in str(e) else 500), {"error": str(e)[:300]}
        finally:
            await session.close()
        out.append(("person", rid, status, answer))
        rid = request_id("failover", step, "assistant")
        r = await http.post(
            "/v1/assistant.ask",
            json={"org": ds.ORG, "namespace": ds.NS_A, "question": query},
            headers={**load.headers["answer_app"], "X-Request-Id": rid},
        )
        out.append(("assistant", rid, r.status_code, _json(r)))
    return out


def _json(r: httpx.Response) -> dict[str, Any]:
    try:
        got = r.json()
    except ValueError:
        return {"text": r.text[:300]}
    return dict(got) if isinstance(got, dict) else {"value": got}


def required_receipts(leg: Leg, shape: Shape) -> None:
    """With `audit_reads_required` at `all` and one replica stopped, three reads answer as
    the shape must, and once the replica is back every served read has its receipt there
    and no refused read has one."""
    run = leg.run
    step = f"receipts-{shape.authority}"
    stop = (
        f"zone:{shape.replicas[1].zone}" if shape.kind == "three_zone" else shape.replicas[1].name
    )
    part: dict[str, Any] = {"shape": shape.kind}
    with dsc.Sweep(run, [RECEIPTS_SETTING]) as sweep:
        sweep.set(RECEIPTS_SETTING, "all")
        with stopped(shape, stop):
            reads = asyncio.run(receipt_reads(run, step))
        part["catch_up_s"] = wait_caught_up(shape)
    counts = receipt_counts(
        run.ch,
        [rid for _k, rid, _s, _a in reads],
        leg="failover",
        step=step,
        replica=shape.replicas[1],
    )
    for kind, rid, status, answer in reads:
        part[kind] = {"status": status, "receipts": counts.get(rid, 0)}
        if why := receipts_miss(shape.kind, status, answer):
            leg.miss(f"{step} {kind}: {why}")
        if status == 200 and counts.get(rid, 0) < 1:
            leg.miss(f"{step} {kind}: a served read has no receipt on the returned replica")
        if status != 200 and counts.get(rid, 0):
            leg.miss(f"{step} {kind}: a refused read has a receipt")
    leg.keep(f"receipts.{shape.authority}", part)


def change_misses(replies: Mapping[str, httpx.Response]) -> list[str]:
    """Each restrictive change's reply must be its usual 2xx with no replica refusal."""
    return [
        f"{what} answered {r.status_code}"
        + ("" if not any(x in r.text for x in REPLICA_REFUSALS) else " for too few replicas")
        for what, r in replies.items()
        if not 200 <= r.status_code < 300 or any(x in r.text for x in REPLICA_REFUSALS)
    ]


def land_misses(replied: Mapping[str, float], landed: Mapping[str, float | None]) -> list[str]:
    """Each journal record's time from its change's reply to its landing, against
    `JOURNAL_LAND_S`; `landed` None: it never landed."""
    out = []
    for record, at in landed.items():
        kind_reply = replied.get(record, min(replied.values(), default=0.0))
        if at is None:
            out.append(f"journal record {record} did not land")
        elif at - kind_reply > JOURNAL_LAND_S:
            out.append(f"journal record {record} landed {at - kind_reply:.0f} s after its change")
    return out


async def wait_landed(ids: Sequence[str], deadline_s: float) -> dict[str, float | None]:
    """When each record id is first held by the journal store, polled every second."""
    store = journal_store.open_store(read_only=True)
    if store is None:
        raise dsc.NotBuilt("no governance journal store is configured")
    pending, landed = set(ids), dict.fromkeys(ids, None)
    t0 = time.time()
    while pending and time.time() - t0 < deadline_s:
        for record in await store.holds(sorted(pending)):
            landed[record] = time.time()
            pending.discard(record)
        if pending:
            await asyncio.sleep(1)
    return landed


def outbox_since(run: dsc.ClassRun, authority: Authority, t0: datetime) -> list[tuple[str, str]]:
    """(record id, kind) of each journal record written since `t0`."""
    if authority == "postgres":

        async def read(pg: Any) -> list[tuple[str, str]]:
            rows = await pg.fetch(
                "SELECT record_id::text, kind FROM governance_outbox "
                "WHERE committed_at >= $1 AND org = $2",
                t0,
                ds.ORG,
            )
            return [(str(r[0]), str(r[1])) for r in rows]

        return _pg_run(run.env, read)
    rows = run.ch.query(
        "SELECT toString(record_id), kind FROM loom.governance_outbox "
        "WHERE committed_at >= {t0:DateTime64(6)} AND org = {org:String}",
        parameters={"t0": t0.replace(tzinfo=None), "org": ds.ORG},
        settings=comment("failover", "journal"),
    ).result_rows
    return [(str(r), str(k)) for r, k in rows]


def restrictive_changes(leg: Leg, shape: Shape) -> None:
    """On two replicas with one stopped (and its Keeper node), a token revocation, a legal
    hold and a memory deletion commit, read as made, land in the journal in time, and
    hold on the replica once it is back."""
    if shape.kind != "two_replica":
        return
    run = leg.run
    step = f"restrictive-{shape.authority}"
    namespace = f"restrictive-{uuid.uuid4().hex[:8]}"
    api = admin_api(run)
    part: dict[str, Any] = {}
    try:
        api.ok("namespace.register", {"org": ds.ORG, "namespace": namespace})
        doc = {
            "org": ds.ORG,
            "namespace": namespace,
            "source_uri": "restrictive/held",
            "title": "held",
            "content": "a document a legal hold keeps",
        }
        api.ok("knowledge.add", doc)
        written = api.ok(
            "memory.set",
            {
                "org": ds.ORG,
                "namespace": namespace,
                "agent": dsc.AGENT,
                "memory_key": "restrictive/forget",
                "value": "a memory the leg deletes",
            },
        )
        memory_id = str(written["memory_id"])
        token = mint_token(f"bench-restrictive-{uuid.uuid4().hex[:8]}", [namespace])
        t0 = datetime.now(UTC)
        with stopped(shape, shape.replicas[1].name):
            replies = {"revocation": revoke(run.base_url, token)}
            replied = {"revocation": time.time()}
            replies["legal hold"] = api.post(
                "knowledge.legal_hold.place",
                {
                    "org": ds.ORG,
                    "namespace": namespace,
                    "reason": "bench matter",
                    "targets": [{"kind": "document", "value": doc["source_uri"]}],
                },
                request_id("failover", step, "hold"),
            )
            replied["legal hold"] = time.time()
            replies["memory deletion"] = api.post(
                "memory.delete",
                {
                    "org": ds.ORG,
                    "namespace": namespace,
                    "agent": dsc.AGENT,
                    "memory_key": "restrictive/forget",
                },
                request_id("failover", step, "delete"),
            )
            replied["memory deletion"] = time.time()
            leg.check(step, change_misses(replies))
            hold = _json(replies["legal hold"]).get("hold") or {}
            reads = Api(run.base_url, token)
            part["token_after"] = reads.post(
                "knowledge.search", search_body(namespace, "held")
            ).status_code
            reads.close()
            got = api.post(
                "knowledge.legal_hold.get",
                {"org": ds.ORG, "namespace": namespace, "hold_id": hold.get("hold_id", "")},
            )
            refused = api.post(
                "knowledge.delete",
                {"org": ds.ORG, "namespace": namespace, "source_uri": doc["source_uri"]},
            )
            gone = api.post("memory.get_by_id", {"org": ds.ORG, "memory_id": memory_id})
            misses = []
            if part["token_after"] != 401:
                misses.append(f"the revoked token answered {part['token_after']}")
            if got.status_code != 200:
                misses.append("the legal hold does not read back")
            if refused.status_code == 200 or "hold" not in refused.text.lower():
                misses.append("the held document's deletion was not refused as held")
            if gone.status_code == 200 and _json(gone).get("found", True):
                misses.append("the deleted memory still reads")
            leg.check(step, misses)
            records = outbox_since(run, shape.authority, t0)
            kinds = dict(records)
            if not kinds:
                leg.miss(f"{step}: the changes wrote no governance journal record")
            landed = asyncio.run(wait_landed(list(kinds), JOURNAL_LAND_S * 2))
            by_record = {
                r: replied.get(_change_of(k), min(replied.values())) for r, k in kinds.items()
            }
            leg.check(step, land_misses(by_record, landed))
            part["journal"] = {
                r: None if at is None else round(at - by_record[r], 1) for r, at in landed.items()
            }
        part["catch_up_s"] = wait_caught_up(shape)
        back = shape.replicas[1]
        sql = sequential("failover", step)
        revoked = replica_query(
            back,
            "SELECT count() FROM loom.revoked_tokens FINAL WHERE jti = {jti:String}",
            {"jti": jti_of(token)},
            settings=sql,
        )[0][0]
        if int(revoked) != 1:
            leg.miss(f"{step}: the returned replica does not hold the revocation")
        if hold.get("hold_id"):
            state = replica_query(
                back,
                "SELECT state FROM loom.legal_holds FINAL WHERE org = {org:String} "
                "AND namespace = {ns:String} AND hold_no = {n:UInt32}",
                {"org": ds.ORG, "ns": namespace, "n": parse_hold_label(hold["hold_id"])},
                settings=sql,
            )
            if not state or state[0][0] != hold.get("state"):
                leg.miss(f"{step}: the returned replica does not hold the legal hold")
        if shape.authority == "clickhouse":
            status = replica_query(
                back,
                "SELECT status FROM loom.memory FINAL WHERE memory_id = {id:UUID}",
                {"id": memory_id},
                settings=sql,
            )
            if status and status[0][0] != "tombstoned":
                leg.miss(f"{step}: the returned replica still holds the deleted memory")
        leg.keep(f"restrictive.{shape.authority}", part)
    finally:
        api.close()


def _change_of(kind: str) -> str:
    """The change a journal record's kind came from."""
    if "revok" in kind:
        return "revocation"
    return "legal hold" if "hold" in kind else "memory deletion"


def failover(run: dsc.ClassRun, put: dsc.Put) -> None:
    leg = Leg("failover", run)
    try:
        shape = read_shape(run.shape_file)
    except ShapeRefused as e:
        leg.withheld = str(e)
        put("leg", leg.row())
        return
    leg.keep("shape", {"name": shape.name, "kind": shape.kind, "authority": shape.authority})
    leg.keep("servers", {s.name: server_version(s.url) for s in shape.servers})
    try:
        leg.keep("catch_up_s", wait_caught_up(shape))
        for part in (stops, zone_loss, required_receipts, restrictive_changes):
            part(leg, shape)
    except Halt as e:
        leg.miss(str(e))
    put("leg", leg.row())


# --- the labelled leg ---------------------------------------------------------------------


LAB_INPUT: Final = "lab-in-{}"
LAB_REVOKE: Final = "lab-rev"
LAB_PREFIX: Final = "labelled/"
SHADOW_RE: Final = r"^.+~derived$"


def label_set_inputs(entries: Sequence[str], n: int = LABEL_SETS) -> list[tuple[str, ...]]:
    """`n` distinct pairs of the input entries, in a fixed order: the label sets the
    shadows cycle through."""
    pairs: list[tuple[str, ...]] = [(a, b) for i, a in enumerate(entries) for b in entries[i + 1 :]]
    if len(pairs) < n:
        raise ValueError(f"{len(entries)} inputs make {len(pairs)} pairs, fewer than {n}")
    return pairs[:n]


def label_sets(entries: Sequence[str]) -> list[tuple[int, tuple[str, ...]]]:
    """(label set id, its input entries) for each set, the id as the server derives it."""
    return [(set_id(keys), keys) for keys in label_set_inputs(entries)]


def shadow_rows(rows: int, share: float) -> int:
    """The shadow rows that make `share` of a target and its shadow: rows / 9 at 10%."""
    return round(rows * share / (1 - share))


def shadow_copy_sql() -> str:
    """Rows `offset` to `offset + rows` of a target's chunks copied into its shadow with a
    label set cycled by row number and no removal entry: real corpus rows and vectors, and
    an insert that changes no existing row."""
    return (
        "INSERT INTO loom.chunks SELECT * REPLACE ("
        "{shadow:String} AS namespace, "
        "concat({prefix:String}, source_uri) AS source_uri, "
        "{sets:Array(UInt64)}[1 + (rowNumberInAllBlocks() + {offset:UInt64}) "
        "% length({sets:Array(UInt64)})] AS label_set_id, "
        "{removed:Array(String)} AS reach_removed) "
        "FROM (SELECT * FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
        "ORDER BY source_uri, chunk_idx LIMIT {rows:UInt64} OFFSET {offset:UInt64})"
    )


def targets_of(run: dsc.ClassRun) -> dict[str, int]:
    """The bench org's document namespaces and their rows, shadows and the legs' own
    namespaces left out."""
    rows = run.ch.query(
        "SELECT namespace, count() FROM loom.chunks WHERE org = {org:String} "
        "AND NOT match(namespace, {shadow:String}) AND NOT startsWith(namespace, 'lab-') "
        "GROUP BY namespace",
        parameters={"org": ds.ORG, "shadow": SHADOW_RE},
        settings=comment("labelled", "targets"),
    ).result_rows
    return {str(ns): int(n) for ns, n in rows}


def incarnations(run: dsc.ClassRun, names: Sequence[str]) -> dict[str, int]:
    """Each namespace's incarnation: 0 for a name never erased."""
    rows = run.ch.query(
        "SELECT namespace, incarnation FROM loom.namespace_incarnations FINAL "
        "WHERE org = {org:String} AND namespace IN {names:Array(String)}",
        parameters={"org": ds.ORG, "names": list(names)},
        settings=comment("labelled", "inputs"),
    ).result_rows
    return {n: dict((str(a), int(b)) for a, b in rows).get(n, 0) for n in names}


def labelled_withheld(run: dsc.ClassRun, targets: Mapping[str, int]) -> str:
    """Why the leg cannot run: no label sets table, or too little disk for phase 2."""
    held = run.ch.query(
        "SELECT count() FROM system.tables WHERE database = 'loom' AND name = 'label_sets'",
        settings=comment("labelled", "preconditions"),
    ).result_rows[0][0]
    if not held:
        return "the store has no label sets table"
    corpus = sum(targets.values())
    if not corpus:
        return "the bench org holds no documents"
    row_bytes = run.ch.query(
        "SELECT sum(bytes_on_disk) / greatest(sum(rows), 1) FROM system.parts "
        "WHERE database = 'loom' AND table = 'chunks' AND active",
        settings=comment("labelled", "preconditions"),
    ).result_rows[0][0]
    need_gb = DISK_SLACK * corpus * float(row_bytes or 0) / 1e9
    free = _free_gb(run.ch)
    if free < need_gb:
        return f"{free:,.0f} GB free, under the {need_gb:,.0f} GB the shadows need"
    return ""


def ensure_inputs(run: dsc.ClassRun, api: Api) -> list[str]:
    """The input namespaces registered once, as label entries `<name>#<incarnation>`."""
    names = [LAB_INPUT.format(i) for i in range(LABEL_INPUTS)]
    for name in [*names, LAB_REVOKE]:
        r = api.post("namespace.register", {"org": ds.ORG, "namespace": name})
        if r.status_code not in (200, 409):
            raise Halt(f"namespace.register {name} answered {r.status_code}: {r.text[:200]}")
    held = incarnations(run, names)
    return [f"{n}#{held[n]}" for n in names]


def write_label_sets(
    run: dsc.ClassRun, targets: Iterable[str], sets: Sequence[tuple[int, tuple[str, ...]]]
) -> None:
    rows = [
        [ds.ORG, shadow_of(ns), sid, [e.split("#")[0] for e in keys], "bench", 0]
        for ns in targets
        for sid, keys in sets
    ]
    for i in range(0, len(rows), AUDIT_BATCH):
        run.ch.insert(
            "label_sets",
            rows[i : i + AUDIT_BATCH],
            column_names=[
                "org",
                "namespace",
                "label_set_id",
                "input_namespaces",
                "actor",
                "removed",
            ],
            database="loom",
            settings=comment("labelled", "label-sets"),
        )


def held_shadow_rows(run: dsc.ClassRun, prefix: str = LAB_PREFIX) -> dict[str, int]:
    """Each target's shadow rows the leg copied, by target."""
    rows = run.ch.query(
        "SELECT namespace, count() FROM loom.chunks WHERE org = {org:String} "
        "AND match(namespace, {shadow:String}) AND startsWith(source_uri, {prefix:String}) "
        "GROUP BY namespace",
        parameters={"org": ds.ORG, "shadow": SHADOW_RE, "prefix": prefix},
        settings=comment("labelled", "seed"),
    ).result_rows
    return {str(ns).removesuffix("~derived"): int(n) for ns, n in rows}


def seed_shadows(
    run: dsc.ClassRun,
    targets: Mapping[str, int],
    want: Mapping[str, int],
    sets: Sequence[int],
    *,
    step: str,
    prefix: str = LAB_PREFIX,
    removed: Sequence[str] = (),
) -> int:
    """Each target's shadow topped up to `want[target]` copied rows; the rows written."""
    have = held_shadow_rows(run, prefix)
    written = 0
    for ns, rows in targets.items():
        add = min(want.get(ns, 0), rows) - have.get(ns, 0)
        if add <= 0:
            continue
        run.ch.command(
            shadow_copy_sql(),
            parameters={
                "shadow": shadow_of(ns),
                "prefix": prefix,
                "sets": list(sets),
                "removed": list(removed),
                "org": ds.ORG,
                "ns": ns,
                "rows": add,
                "offset": have.get(ns, 0),
            },
            settings={**comment("labelled", step), "max_execution_time": 0},
        )
        written += add
    progress("labelled", step, f"{written:,} shadow rows written")
    return written


@dataclass
class Paired:
    """The run-read cost: latency of reads inside a run and of the same reads outside."""

    inside: list[float] = field(default_factory=list)
    outside: list[float] = field(default_factory=list)
    failed: int = 0

    def added_p95_ms(self) -> float:
        return round(_pct(self.inside, 0.95) - _pct(self.outside, 0.95), 1)


def paired_miss(paired: Paired) -> str:
    if not paired.inside or not paired.outside:
        return "the paired reads answered nothing"
    added = paired.added_p95_ms()
    if added > RUN_READ_ADDED_P95_MS:
        return f"a read inside a run adds {added} ms at p95, over {RUN_READ_ADDED_P95_MS}"
    return ""


async def paired_reads(run: dsc.ClassRun, run_id: str, step: str) -> Paired:
    """`PAIRED_CALLS` bot searches inside the run and as many outside it, interleaved at
    one a second."""
    load = need_load(run)
    got = Paired()
    n = PAIRED_CALLS * 2
    async with httpx.AsyncClient(
        base_url=run.base_url, timeout=dsl.REQUEST_TIMEOUT_S, headers=load.headers["bot"]
    ) as http:

        async def one(i: int) -> None:
            extra = {"run_id": run_id} if i % 2 == 0 else {}
            body = search_body(ds.NS_A, ds.query_text(load.docs.rng), **extra)
            t = time.perf_counter()
            status = await _status(http, "/v1/search.query", body, request_id("labelled", step, i))
            ms = (time.perf_counter() - t) * 1000
            if status != 200:
                got.failed += 1
            else:
                (got.inside if i % 2 == 0 else got.outside).append(ms)

        await open_loop_at(schedule([(float(n), 1.0)]), dsc.MAX_IN_FLIGHT, one, span_s=float(n))
    return got


def derived_scope_listed(status: Mapping[str, Any]) -> bool:
    """Whether a documents status lists a derived scope with its parts and loaded bytes."""
    for c in status.get("classes") or []:
        for s in c.get("scopes") or []:
            named = "derived" in str(s.get("scope") or "") or "derived" in str(s.get("label") or "")
            if named and s.get("parts") is not None and s.get("memory_bytes") is not None:
                return True
    return False


def report_lists(entries: Iterable[Mapping[str, Any]], targets: Iterable[str]) -> list[str]:
    """The targets whose derived scope the vector report does not list."""
    listed = {e.get("namespace") for e in entries if e.get("scope") == "derived"}
    return [t for t in targets if t not in listed]


def report_entries(api: Api) -> list[dict[str, Any]]:
    """Every page of the documents vector report for the bench org."""
    out: list[dict[str, Any]] = []
    cursor = None
    while True:
        page = api.ok(
            "knowledge.vector_search_report",
            {"org": ds.ORG, "vector_class": "documents", "page_size": 200, "cursor": cursor},
        )
        out += page.get("entries") or []
        cursor = page.get("next_cursor")
        if not cursor:
            return out


def labelled_phase(leg: Leg, targets: Mapping[str, int], share: str, sample: Sequence[str]) -> None:
    """The mix with the shadows at `share`, the run-read cost beside it, and the reports."""
    run = leg.run
    step = f"labelled-{share}"
    bot = class_api(run, "bot")
    api = admin_api(run)
    try:
        run_id = begin_run(
            bot, ds.NS_A, f"paired reads at {share}", request_id("labelled", step, "run")
        )

        async def reads() -> Paired:
            return await paired_reads(run, run_id, step)

        window, paired = beside_mix(run, step, float(PAIRED_CALLS * 2), reads)
        judge_window(leg, window)
        if why := paired_miss(paired):
            leg.miss(f"{step}: {why}")
        unlisted_status = [
            ns
            for ns in sample
            if not derived_scope_listed(
                api.ok(
                    "knowledge.vector_search_status",
                    {"org": ds.ORG, "namespace": ns, "vector_class": "documents"},
                )
            )
        ]
        if unlisted_status:
            leg.miss(f"{step}: no derived scope in the status of {len(unlisted_status)} targets")
        with dsc.Sweep(run, [REPORT_SHARE_SETTING]) as sweep:
            sweep.set(REPORT_SHARE_SETTING, REPORT_SHARE)
            unlisted = report_lists(report_entries(api), sample)
        if unlisted:
            leg.miss(
                f"{step}: the vector report lists no derived scope for {len(unlisted)} targets"
            )
        held = held_shadow_rows(run)
        leg.keep(
            f"phases.{share}",
            {
                "shadow_rows": sum(held.values()),
                "target_rows": sum(targets.values()),
                "share": round(
                    sum(held.values()) / max(1, sum(held.values()) + sum(targets.values())), 3
                ),
                "inside_p95_ms": round(_pct(paired.inside, 0.95), 1),
                "outside_p95_ms": round(_pct(paired.outside, 0.95), 1),
                "added_p95_ms": paired.added_p95_ms() if paired.inside and paired.outside else None,
                "paired_failed": paired.failed,
                "status_unlisted": len(unlisted_status),
                "report_unlisted": len(unlisted),
            },
        )
    finally:
        bot.close()
        api.close()


def condition_count(rows: Iterable[Sequence[Any]], rids: Iterable[str]) -> int:
    """The statements of the given requests whose text names `reach_removed`: rows are
    (query_id, query). A statement belongs to a request when its id is the request id, a
    colon and more."""
    prefixes = tuple(f"{rid}:" for rid in rids)
    return sum(
        1 for qid, query in rows if str(qid).startswith(prefixes) and "reach_removed" in str(query)
    )


CONDITION_SQL: Final = (
    "SELECT query_id, query FROM clusterAllReplicas(default, system.query_log) "
    "WHERE type = 'QueryFinish' AND event_time >= toDateTime({since:UInt32}) "
    "AND arrayExists(r -> startsWith(query_id, concat(r, ':')), {rids:Array(String)}) "
    "AND position(query, 'reach_removed') > 0"
)


def filtered_counts(rows: Iterable[Sequence[Any]], holder: Mapping[str, str]) -> Counter[str]:
    """The holder's statements that read under the label predicate, by the target each
    request searched: rows are (query_id, query), `holder` maps request id to target."""
    out: Counter[str] = Counter()
    for qid, query in rows:
        target = holder.get(str(qid).split(":", 1)[0])
        if target is not None and "label_set_id" in str(query):
            out[target] += 1
    return out


FILTERED_SQL: Final = (
    "SELECT query_id, query FROM clusterAllReplicas(default, system.query_log) "
    "WHERE type = 'QueryFinish' AND event_time >= toDateTime({since:UInt32}) "
    "AND arrayExists(r -> startsWith(query_id, concat(r, ':')), {rids:Array(String)}) "
    "AND position(query, 'label_set_id') > 0"
)


def filtered_misses(sent: Mapping[str, int], counted: Mapping[str, int]) -> list[str]:
    """The targets whose label-filtered statements fall short of `FILTERED_RISE` of the
    holder's searches sent to them."""
    return [
        f"{t}: {counted.get(t, 0)} filtered statements for {n} searches"
        for t, n in sent.items()
        if counted.get(t, 0) < FILTERED_RISE * n
    ]


def chunk_snapshot(run: dsc.ClassRun, shadows: Sequence[str]) -> tuple[int, int]:
    got = run.ch.query(
        "SELECT count(), sum(cityHash64(tuple(*))) FROM loom.chunks "
        "WHERE org = {org:String} AND namespace IN {shadows:Array(String)}",
        parameters={"org": ds.ORG, "shadows": list(shadows)},
        settings={**comment("labelled", "snapshot"), "max_execution_time": 0},
    ).result_rows[0]
    return int(got[0]), int(got[1])


@dataclass
class RevokeStream:
    """What the leg sent beside a revoke: the holder's searches (request id to target),
    per target, the public searches and the writes."""

    holder: dict[str, str] = field(default_factory=dict)
    sent: Counter[str] = field(default_factory=Counter)
    public_ms: list[float] = field(default_factory=list)
    public_failed: int = 0
    writes: int = 0
    writes_failed: int = 0


async def revoke_stream(
    run: dsc.ClassRun, holder: str, targets: Sequence[str], step: str, seconds: float
) -> RevokeStream:
    """The holder's searches over the targets, public searches, and bot writes, spread
    over `seconds`."""
    load = need_load(run)
    got = RevokeStream()
    calls = HOLDER_SEARCHES + HOLDER_SEARCHES + SAMPLE_WRITES
    rate = calls / seconds
    async with httpx.AsyncClient(base_url=run.base_url, timeout=dsl.REQUEST_TIMEOUT_S) as http:

        async def one(i: int) -> None:
            query = ds.query_text(load.docs.rng)
            if i % 5 in (0, 1) and len(got.holder) < HOLDER_SEARCHES:
                target = targets[len(got.holder) % len(targets)]
                rid = request_id("labelled", f"{step}-holder", len(got.holder))
                got.holder[rid] = target
                got.sent[target] += 1
                await _post_as(http, holder, "/v1/search.query", search_body(target, query), rid)
            elif i % 5 in (2, 3):
                t = time.perf_counter()
                r = await _post_as(
                    http,
                    token_of(load.headers["bot"]),
                    "/v1/search.query",
                    {"org": ds.ORG, "query": query, "audience": "public", "top_k": 10},
                    request_id("labelled", step, f"public-{i}"),
                )
                if r is None or r.status_code != 200:
                    got.public_failed += 1
                else:
                    got.public_ms.append((time.perf_counter() - t) * 1000)
            else:
                got.writes += 1
                r = await _post_as(
                    http,
                    token_of(load.headers["bot"]),
                    "/v1/memory.set",
                    {
                        "org": ds.ORG,
                        "namespace": ds.NS_BACKFILL,
                        "agent": dsc.AGENT,
                        "memory_key": f"labelled/{step}/{i}",
                        "value": f"write {i} beside the revoke",
                    },
                    request_id("labelled", step, f"write-{i}"),
                )
                if r is None or r.status_code != 200:
                    got.writes_failed += 1

        await open_loop_at(schedule([(seconds, rate)]), dsc.MAX_IN_FLIGHT, one, span_s=seconds)
    return got


async def _post_as(
    http: httpx.AsyncClient, token: str, path: str, body: Mapping[str, Any], rid: str
) -> httpx.Response | None:
    try:
        return await http.post(
            path,
            json=dict(body),
            headers={"Authorization": f"Bearer {token}", "X-Request-Id": rid},
        )
    except httpx.HTTPError:
        return None


def revoke_misses(
    stream: RevokeStream, conditions: int, before: tuple[int, int], after: tuple[int, int]
) -> list[str]:
    """What the revoke broke: a holder's statement with a removal condition, a moved row,
    a failed write, or public reads off the knowledge targets."""
    misses = []
    if conditions:
        misses.append(f"{conditions} of the holder's statements carry a removal condition")
    if before != after:
        misses.append("the shadows' rows changed under the revoke")
    if stream.writes_failed:
        misses.append(f"{stream.writes_failed} of {stream.writes} writes failed")
    if stream.public_failed:
        misses.append(f"{stream.public_failed} public searches failed")
    if stream.public_ms and (
        _pct(stream.public_ms, 0.95) > KNOWLEDGE_P95_MS
        or _pct(stream.public_ms, 0.99) > KNOWLEDGE_P99_MS
    ):
        misses.append("public searches missed the knowledge targets")
    return misses


def sample_writes(
    run: dsc.ClassRun, bot_token: str, targets: Sequence[str], step: str
) -> tuple[int, list[str]]:
    """A bot that read the revoked input writes one document to each target, so the
    server labels each into the target's shadow; the label set and removal entries it
    stored."""
    bot = Api(run.base_url, bot_token)
    try:
        bot.ok(
            "knowledge.search",
            search_body(LAB_REVOKE, "status"),
            request_id("labelled", step, "read"),
        )
        for i, ns in enumerate(targets):
            bot.ok(
                "knowledge.bulk_add",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "entries": [
                        {
                            "source_uri": f"labelled-rev/{step}/{j}",
                            "content": f"sample row {j} written after reading the revoked input",
                        }
                        for j in range(max(1, SAMPLE_WRITES // len(targets)))
                    ],
                },
                request_id("labelled", step, f"bulk-{i}"),
            )
    finally:
        bot.close()
    got = run.ch.query(
        "SELECT label_set_id, reach_removed, count() FROM loom.chunks "
        "WHERE org = {org:String} AND namespace IN {shadows:Array(String)} "
        "AND startsWith(source_uri, {p:String}) GROUP BY label_set_id, reach_removed "
        "ORDER BY count() DESC LIMIT 1",
        parameters={
            "org": ds.ORG,
            "shadows": [shadow_of(t) for t in targets],
            "p": f"labelled-rev/{step}/",
        },
        settings=comment("labelled", step),
    ).result_rows
    if not got:
        raise Halt(f"{step}: the bot's writes reached no shadow")
    return int(got[0][0]), [str(e) for e in got[0][1]]


def revoke_part(leg: Leg, targets: Mapping[str, int], method: str) -> None:
    """The grant to everyone behind the revoke targets' rows revoked with each target on
    `method`: reads keep their targets, the holder's statements carry no removal
    condition, no row moves and no write fails."""
    run = leg.run
    step = f"labelled-revoke-{method}"
    chosen = sorted(targets, key=lambda t: -targets[t])[:REVOKE_TARGETS]
    api = admin_api(run)
    try:
        for ns in chosen:
            dsc.set_method(run, ns, method)
        api.ok(
            "grants.create",
            {"org": ds.ORG, "namespace": LAB_REVOKE, "subject": "everyone", "role": "viewer"},
        )
        bot_token = mint_token(f"bench-labelled-{method}", [LAB_REVOKE, *chosen], "writer")
        label, entries = sample_writes(run, bot_token, chosen, step)
        each = max(1, round(REVOKE_SHARE * run.size.largest / len(chosen)))
        seed_shadows(
            run,
            {ns: targets[ns] for ns in chosen},
            dict.fromkeys(chosen, each),
            [label],
            step=step,
            prefix=f"labelled-rev-{method}/",
            removed=entries,
        )
        shadows = [shadow_of(t) for t in chosen]
        before = chunk_snapshot(run, shadows)
        api.ok("grants.revoke", {"org": ds.ORG, "namespace": LAB_REVOKE, "subject": "everyone"})
        since = time.time() - 5
        holder = mint_token(f"bench-holder-{method}", [LAB_REVOKE, *chosen])
        seconds = float(WINDOW_S)

        async def stream() -> RevokeStream:
            return await revoke_stream(run, holder, chosen, step, seconds)

        window, got = beside_mix(run, step, seconds, stream)
        judge_window(leg, window)
        flush_logs(run.ch, log="query_log")
        logged = {"since": int(since), "rids": list(got.holder)}
        rows = run.ch.query(
            CONDITION_SQL, parameters=logged, settings=comment("labelled", step)
        ).result_rows
        conditions = condition_count(rows, got.holder)
        after = chunk_snapshot(run, shadows)
        counted = filtered_counts(
            run.ch.query(
                FILTERED_SQL, parameters=logged, settings=comment("labelled", step)
            ).result_rows,
            got.holder,
        )
        leg.check(step, revoke_misses(got, conditions, before, after))
        leg.check(step, filtered_misses(got.sent, counted))
        leg.keep(
            f"revoke.{method}",
            {
                "targets": len(chosen),
                "rows_per_target": each,
                "label_set_id": str(label),
                "holder_searches": len(got.holder),
                "holder_conditions": conditions,
                "snapshot_equal": before == after,
                "writes": got.writes,
                "writes_failed": got.writes_failed,
                "filtered": dict(counted),
            },
        )
    finally:
        api.close()


def labelled(run: dsc.ClassRun, put: dsc.Put) -> None:
    leg = Leg("labelled", run)
    try:
        need_load(run)
        targets = targets_of(run)
        if why := labelled_withheld(run, targets):
            leg.withheld = why
        else:
            api = admin_api(run)
            try:
                sets = label_sets(ensure_inputs(run, api))
            finally:
                api.close()
            write_label_sets(run, targets, sets)
            ids = [sid for sid, _keys in sets]
            sample = sorted(targets, key=lambda t: -targets[t])[:REPORT_SAMPLE]
            for share, fraction in (("10", 0.1), ("50", 0.5)):
                want = {ns: shadow_rows(rows, fraction) for ns, rows in targets.items()}
                seed_shadows(run, targets, want, ids, step=f"labelled-{share}")
                labelled_phase(leg, targets, share, sample)
            for method in ("hnsw", "codes_first"):
                revoke_part(leg, targets, method)
    except dsc.NotBuilt as e:
        leg.withheld = str(e)
    except Halt as e:
        leg.miss(str(e))
    put("leg", leg.row())


# --- the governance leg: pure checks ------------------------------------------------------


PERSON_NAME: Final = "Robin Vale"
PERSON_EMAIL: Final = "robin.vale@example.com"
SECOND_NAME: Final = "Kai Moreno"
SECOND_EMAIL: Final = "kai.moreno@example.com"
OTHER_NAME: Final = "Sam Okafor"
OTHER_EMAIL: Final = "sam.okafor@example.com"
EDITOR_NAME: Final = "Ari Lund"  # the other author who revises the person's items
GOV_USER: Final = "u-gov"
EXPORT_USER: Final = "u-export"
PERSON_MAIN_NS: Final = "gov-person-main"
PERSON_NS: Final = "gov-person-{}"
DERIVED_NS: Final = "gov-derived-{}"
ADDED_NS: Final = "gov-added"
SECOND_NS: Final = "gov-second"
IDLE_NS: Final = "gov-idle-{}"
REQUESTER: Final = "bench-governance@example.com"
DERIVED_KINDS: Final = ("memory", "document", "shadow", "decision")
WORD = re.compile(r"[a-z0-9]+")


def planned_rates(plan: Mapping[str, Any]) -> dict[str, float]:
    """The audit and receipt rates (rows a second) an earlier report measured: its
    governance row's, else a `rates` object at its top; {} when it holds neither."""
    measured = (((plan.get("legs") or {}).get("governance") or {}).get("leg") or {}).get(
        "measured"
    ) or {}
    rates = measured.get("rates") or plan.get("rates") or {}
    try:
        return {"audit": float(rates["audit"]), "receipts": float(rates["receipts"])}
    except (KeyError, TypeError, ValueError):
        return {}


def preview_bound(plan: Mapping[str, Any], cls: str) -> tuple[float, str]:
    """The preview time bound and where it comes from: a lower `preview_s` the earlier
    report's governance row measured when it passed at the same class, else
    `PREVIEW_DEADLINE_S`."""
    row = ((plan.get("legs") or {}).get("governance") or {}).get("leg") or {}
    earlier = (row.get("measured") or {}).get("preview_s")
    if (
        plan.get("class") == cls
        and row.get("verdict") == "pass"
        and isinstance(earlier, int | float)
        and 0 < earlier < PREVIEW_DEADLINE_S
    ):
        return float(earlier), "an earlier passing run of this class"
    return float(PREVIEW_DEADLINE_S), "the preview deadline"


def rate_unresolved(measured: Mapping[str, float], planned: Mapping[str, float]) -> str:
    """'' when the run's audit and receipt rates are within `RATE_SLACK` of the planned
    ones; else why the seeded history is no evidence."""
    over = [
        f"{k} {measured[k]:.2f}/s over {planned[k]:.2f}/s"
        for k in ("audit", "receipts")
        if k in measured and k in planned and measured[k] > planned[k] * RATE_SLACK
    ]
    return f"seeded below the measured rate ({'; '.join(over)})" if over else ""


def receipts_clone_sql(table: str, *, user: bool = False, namespace: bool = False) -> str:
    """Read receipts cloned from the bench org's latest 1,000 into the history: each row
    gets its own time, request id under the step's seed name and receipt id, and with
    `user` or `namespace` the step's user id or namespace."""
    user_col = ", {user:String} AS user_id" if user else ""
    user_col += ", {ns:String} AS namespace" if namespace else ""
    return (
        f"INSERT INTO loom.{table} SELECT t.* REPLACE ("
        "now() - toIntervalSecond("
        "intDiv(n.number * {span_s:UInt64}, {total:UInt64}) + 3600) AS ts, "
        "concat('class-seed-', {seed:String}, '-', "
        "toString(rowNumberInAllBlocks())) AS request_id, "
        f"generateUUIDv4() AS receipt_id{user_col}) "
        f"FROM (SELECT * FROM loom.{table} WHERE org = {{org:String}} "
        "ORDER BY ts DESC LIMIT 1000) AS t "
        "CROSS JOIN numbers({per_template:UInt64}) AS n"
    )


SECTION_KEYS: Final = {"read_receipts": "receipt_id", "agent_events": "request_id"}


def row_key(section: str, row: Mapping[str, Any]) -> str:
    """A row's identity in its section: a receipt's id, a ledger row's request id, else
    the row itself."""
    key = SECTION_KEYS.get(section)
    if key and row.get(key):
        return str(row[key])
    return json.dumps(row, sort_keys=True, default=str)


def export_misses(
    sections: Mapping[str, Sequence[Mapping[str, Any]]], expected: Mapping[str, int]
) -> list[str]:
    """A row an export returned twice, or a section short of its expected count."""
    misses = []
    for name, rows in sections.items():
        seen = Counter(row_key(name, r) for r in rows)
        twice = sum(n - 1 for n in seen.values() if n > 1)
        if twice:
            misses.append(f"{name}: {twice} rows returned twice")
    for name, want in expected.items():
        got = len(sections.get(name) or [])
        if got < want:
            misses.append(f"{name}: {got} rows of {want}")
    return misses


def searched_of(answer: Mapping[str, Any]) -> list[str]:
    """The namespaces a preview searched: one block each."""
    return [str(b.get("namespace")) for b in answer.get("namespaces") or []]


def coverage_misses(
    answers: Sequence[Mapping[str, Any]], org_namespaces: Iterable[str]
) -> list[str]:
    """Every namespace of the org searched exactly once over the previews."""
    seen = Counter(ns for a in answers for ns in searched_of(a))
    misses = [f"{ns} searched {n} times" for ns, n in sorted(seen.items()) if n > 1]
    never = sorted(set(org_namespaces) - set(seen))
    if never:
        misses.append(f"{len(never)} namespaces never searched (first {never[0]})")
    if answers and answers[-1].get("unchecked_namespaces"):
        misses.append("the last preview still leaves namespaces unchecked")
    return misses


def cap_misses(answers: Sequence[Mapping[str, Any]]) -> list[str]:
    """A namespace block listing more than the shipped caps: live documents, or derived
    rows of one kind."""
    misses = []
    for i, a in enumerate(answers):
        for b in a.get("namespaces") or []:
            live = [d for d in b.get("documents") or [] if not d.get("deleted")]
            if len(live) > DOCS_LISTED_CAP:
                misses.append(f"preview {i} lists {len(live)} documents in {b.get('namespace')}")
            kinds = Counter(r.get("kind") for r in b.get("derived_rows") or [])
            for kind, n in kinds.items():
                if n > DERIVED_LISTED_CAP:
                    misses.append(f"preview {i} lists {n} {kind} rows in {b.get('namespace')}")
    return misses


def added_misses(answers: Sequence[Mapping[str, Any]], added: Collection[str]) -> list[str]:
    """Each preview carries every added row (`<namespace>/<key>`): listed where the answer
    lists them all, counted in its total otherwise, and never among a block's derived
    rows past the cap."""
    misses = []
    for i, a in enumerate(answers):
        listed = {f"{r.get('namespace')}/{r.get('key')}" for r in a.get("added_rows") or []}
        total = int(a.get("added_rows_total") or len(listed))
        if a.get("added_next") is None and (gone := set(added) - listed):
            misses.append(f"preview {i} drops {len(gone)} added rows")
        elif total < len(added):
            misses.append(f"preview {i} carries {total} of {len(added)} added rows")
        more = {
            b.get("namespace")
            for b in a.get("namespaces") or []
            if b.get("derived_more") and b.get("namespace") == ADDED_NS
        }
        if more:
            misses.append(f"preview {i} counts added rows in derived_more")
    return misses


def namespace_limit_miss(count: int, limit: int) -> str:
    """The org-wide preview cannot cover a class with more namespaces than its limit."""
    if count > limit:
        return f"the class's namespace count {count:,} passes the org-wide preview limit {limit:,}"
    return ""


def preview_time_miss(preview_s: float, bound_s: float) -> str:
    if preview_s > bound_s:
        return f"the previews took {preview_s:,.0f} s, past the {bound_s:,.0f} s bound"
    return ""


def words_of(text: str) -> list[str]:
    return WORD.findall(text.lower())


def holds_run(message: str, text: str, run: int = QUOTE_RUN) -> bool:
    """Whether `text` holds `run` consecutive words of `message`."""
    said = words_of(message)
    grams = {tuple(said[i : i + run]) for i in range(len(said) - run + 1)}
    held = words_of(text)
    return any(tuple(held[i : i + run]) in grams for i in range(len(held) - run + 1))


def removed_status(message: str, retained: Iterable[str]) -> Literal["erased", "already_removed"]:
    """What a receipt must say of a removed message: `erased` where a retained revision
    or restorable head holds a run of `QUOTE_RUN` of its words, else `already_removed`."""
    return "erased" if any(holds_run(message, t) for t in retained) else "already_removed"


def refusal_of(body: Any) -> tuple[str, list[tuple[str, str]]]:
    """The `reason` and the `documents` ((namespace, source_uri)) a refusal names,
    wherever its error object nests them."""
    stack: list[Any] = [body]
    reason: str = ""
    docs: list[tuple[str, str]] = []
    while stack:
        at = stack.pop()
        if isinstance(at, dict):
            if isinstance(at.get("reason"), str) and not reason:
                reason = at["reason"]
            if isinstance(at.get("documents"), list) and not docs:
                docs = [
                    (str(d.get("namespace")), str(d.get("source_uri")))
                    for d in at["documents"]
                    if isinstance(d, dict)
                ]
            stack.extend(at.values())
        elif isinstance(at, list):
            stack.extend(at)
    return reason, docs


def confirm_misses(status: int, body: Any, failure: str = "") -> list[str]:
    """A confirmation must be accepted: no `preview_stale`, and no saga ending
    `SpeakerScopeTooLarge`."""
    misses = []
    reason, _docs = refusal_of(body)
    if status != 200:
        misses.append(f"refused {status} {reason or ''}".strip())
    if "SpeakerScopeTooLarge" in failure or "SpeakerScopeTooLarge" in json.dumps(body):
        misses.append("ended SpeakerScopeTooLarge")
    return misses


def stale_refusal_misses(status: int, body: Any, edited: Collection[tuple[str, str]]) -> list[str]:
    """The second erasure's confirmation must be refused stale naming only edited
    documents."""
    reason, docs = refusal_of(body)
    if status == 200 or reason != "preview_stale":
        return [f"not refused as stale (answered {status} {reason})"]
    outside = [d for d in docs if d not in edited]
    return [f"names {len(outside)} documents outside the edited ones"] if outside else []


def receipt_misses(
    receipt: Mapping[str, Any],
    *,
    already_removed: int,
    erased_removed: int,
    derived_floor: int,
    cleared: int,
    added: int,
) -> list[str]:
    """What a person erasure's receipt must say: the removed messages by expected status,
    the derived rows erased and scrubbed, and every added row erased, none refused."""
    misses = []
    got_removed = int(receipt.get("already_removed") or 0)
    if got_removed != already_removed:
        misses.append(f"already_removed {got_removed}, expected {already_removed}")
    if erased_removed and int(receipt.get("documents_rewritten") or 0) < erased_removed:
        misses.append("removed messages held by retained revisions were not erased")
    erased = sum((receipt.get("derived_erased") or {}).values())
    if erased < derived_floor:
        misses.append(f"derived_erased {erased}, under {derived_floor}")
    scrubbed = sum((receipt.get("derived_scrubbed") or {}).values())
    if scrubbed < cleared:
        misses.append(f"derived_scrubbed {scrubbed}, under the {cleared} cleared rows")
    added_erased = sum((receipt.get("added_erased") or {}).values())
    if added_erased < added:
        misses.append(f"added rows erased {added_erased} of {added}")
    refused = [r for r in receipt.get("added_rows") or [] if r.get("outcome") == "refused"]
    if refused:
        misses.append(f"{len(refused)} added rows refused")
    return misses


def history_misses(histories: Mapping[str, Any], canary: str) -> list[str]:
    """A kept, scrubbed row whose history still holds the person's words."""
    return [
        f"{key}: a version still holds the person's words"
        for key, rows in histories.items()
        if canary.lower() in json.dumps(rows, default=str).lower()
    ]


def split_residue(
    doc_hits: Mapping[tuple[str, str], int], held: Collection[tuple[str, str]]
) -> tuple[int, int]:
    """(residue, held): a document the erasure recorded as held is skipped and counted
    held, never residue; a hold placed later hides nothing."""
    residue = sum(n for d, n in doc_hits.items() if d not in held)
    return residue, sum(1 for d in doc_hits if d in held)


def identifier_misses(
    exit_code: int, wall_s: float, found: Collection[str], added: Collection[str]
) -> list[str]:
    """The identifier search must answer in every namespace, within `SEARCH_DEADLINE_S`,
    and find every added memory."""
    misses = []
    if exit_code != 0:
        misses.append(f"the search loop stopped (exit {exit_code}): a namespace did not answer")
    if wall_s > SEARCH_DEADLINE_S:
        misses.append(f"the search took {wall_s:.0f} s, past {SEARCH_DEADLINE_S}")
    if lacking := set(added) - set(found):
        misses.append(f"the hits lack {len(lacking)} of the added memories")
    return misses


def erasure_misses(status: Mapping[str, Any], wall_s: float) -> list[str]:
    """An erasure must end `completed` within `ERASURE_DEADLINE_S` with no copy left."""
    misses = []
    if status.get("status") != "completed":
        misses.append(f"ended {status.get('status')} ({status.get('failure_reason') or '-'})")
    if wall_s > ERASURE_DEADLINE_S:
        misses.append(f"took {wall_s:.0f} s, past {ERASURE_DEADLINE_S}")
    left = [
        f"{c.get('store')} {c.get('residue')}"
        for c in status.get("copies_reached") or []
        if (c.get("residue") or 0) > 0
    ]
    if left:
        misses.append(f"copies left: {', '.join(left)}")
    return misses


@dataclass
class VerifierSample:
    at: float
    behind: bool
    last_duration_s: float | None
    lag_windows: int
    open_since: int  # epoch seconds; 0 for none


def verifier_misses(samples: Sequence[VerifierSample], interval_s: float) -> list[str]:
    """The audit verifier keeps up: never behind, at most one window unsealed, no pass
    longer than its interval, and no verification open past `VERIFY_OPEN_S` for
    `VERIFY_OPEN_FOR_S` in a row."""
    misses = []
    if any(s.behind for s in samples):
        misses.append("the verifier fell behind")
    if (lag := max((s.lag_windows for s in samples), default=0)) > 1:
        misses.append(f"{lag} windows unsealed")
    longest = max((s.last_duration_s or 0.0 for s in samples), default=0.0)
    if longest > interval_s:
        misses.append(f"a pass took {longest:.0f} s, over its {interval_s:.0f} s interval")
    run_start = None
    for s in samples:
        late = s.open_since and s.at - s.open_since > VERIFY_OPEN_S
        if late:
            run_start = s.at if run_start is None else run_start
            if s.at - run_start >= VERIFY_OPEN_FOR_S:
                misses.append("a verification stayed open past the alert's bound")
                break
        else:
            run_start = None
    return misses


def pack_misses(
    files: Sequence[Mapping[str, Any]], again: Sequence[Mapping[str, Any]], cap: int
) -> list[str]:
    """The pack under the cap, and every file's digest unchanged by idle namespaces."""
    misses = []
    total = sum(int(f.get("bytes") or 0) for f in files)
    if total > cap:
        misses.append(f"the pack is {total:,} bytes, over the {cap:,} cap")
    first = {str(f.get("name")): f.get("sha256") for f in files}
    second = {str(f.get("name")): f.get("sha256") for f in again}
    changed = sorted(n for n in set(first) | set(second) if first.get(n) != second.get(n))
    if changed:
        misses.append(f"idle namespaces changed {', '.join(str(c) for c in changed)}")
    return misses


# --- the governance leg: seeding ----------------------------------------------------------


DOC_TABLES: Final = frozenset({"documents", "chunks"})
SDK: Final = Path(__file__).resolve().parents[1] / "sdk" / "python"


def sdk() -> Any:
    """The checkout's `loom.erasure`, whose request builder and search script the leg
    uses as the CLI and the dashboard do."""
    if str(SDK) not in sys.path:
        sys.path.insert(0, str(SDK))
    import loom.erasure

    return loom.erasure


SEED_IN_FLIGHT: Final = 32
SEED_RATE_WRITES: Final = 20.0  # seeded writes a second through the server
DECISIONS_STALL_S: Final = 1_800.0
# Stored bytes of a seeded row, compressed, for the history's disk check: generous, so the
# check refuses before a seed fills the disk rather than after.
AUDIT_ROW_BYTES: Final = 600
RECEIPT_ROW_BYTES: Final = 300
INGEST_STALL_S: Final = 1_800.0


@dataclass
class Gov:
    """The governance leg's state as it goes: what it seeded, previewed and erased."""

    leg: Leg
    api: Api
    plan: dict[str, Any]
    tmp: Path
    canary: str = field(default_factory=lambda: f"cy{uuid.uuid4().hex[:12]}")
    canary2: str = field(default_factory=lambda: f"cz{uuid.uuid4().hex[:12]}")
    canary_user: str = field(default_factory=lambda: f"cu{uuid.uuid4().hex[:12]}")
    items: dict[str, list[str]] = field(default_factory=dict)  # namespace -> item uris
    shared: set[str] = field(default_factory=set)  # items with another author
    added: list[str] = field(default_factory=list)  # <namespace>/<memory id>
    cleared: list[tuple[str, str, str]] = field(default_factory=list)  # (ns, memory key, value)
    removed: list[tuple[str, str, str]] = field(default_factory=list)  # (ns, uri, message)
    second: list[tuple[str, str]] = field(default_factory=list)  # (ns, uri)
    erasures: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    samples: list[VerifierSample] = field(default_factory=list)

    @property
    def run(self) -> dsc.ClassRun:
        return self.leg.run

    def sql(self, sql: str, params: Mapping[str, Any] | None = None, *, step: str) -> list[Any]:
        return list(
            self.run.ch.query(
                sql, parameters=dict(params or {}), settings=comment("governance", step)
            ).result_rows
        )

    def scalar(self, sql: str, params: Mapping[str, Any] | None = None, *, step: str) -> Any:
        return self.sql(sql, params, step=step)[0][0]

    def env(self) -> dict[str, str]:
        """The environment of a Loom CLI call under the admin token: the checkout's SDK
        first on the module path, and a `loom` command in the leg's directory, which the
        identifier search's script calls."""
        shim = self.tmp / "bin" / "loom"
        if not shim.exists():
            shim.parent.mkdir(exist_ok=True)
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m loom "$@"\n', encoding="utf-8")
            shim.chmod(0o700)
        return {
            **os.environ,
            **self.run.env,
            "PATH": f"{shim.parent}:{Path(sys.executable).parent}:{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(SDK),
            "LOOM_API_KEY": token_of(self.run.admin),
            "LOOM_BASE_URL": self.run.base_url,
        }

    def cli(
        self, *args: str, timeout: float = ERASURE_DEADLINE_S
    ) -> subprocess.CompletedProcess[str]:
        """The Loom CLI under the admin token, without a shell."""
        return subprocess.run(
            [sys.executable, "-m", "loom", *args],
            env=self.env(),
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )


def gov_withheld(g: Gov) -> str:
    """Why the governance leg cannot run, '' when it can."""
    run = g.run
    if not g.plan:
        return "no --plan-rates report"
    if not planned_rates(g.plan):
        return "the --plan-rates report holds no audit and receipt rates"
    held = g.scalar(
        "SELECT uniqExact(namespace) FROM loom.chunks WHERE org = {org:String}",
        {"org": ds.ORG},
        step="preconditions",
    )
    if int(held) < run.size.namespaces:
        want = run.size.namespaces
        return f"the bench org holds {int(held):,} namespaces, under the class's {want:,}"
    if int(g.scalar("SELECT count() FROM loom.audit_checkpoints", step="preconditions")):
        return (
            "the audit chain has sealed windows already, so seeded history would read as tampered"
        )
    cap = run.setting(EXPORT_CAP_SETTING)
    if int(cap) != EXPORT_CAP_DEFAULT:
        return f"{EXPORT_CAP_SETTING} is {cap}, not its default"
    rates = planned_rates(g.plan)
    per_s = rates["audit"] * AUDIT_ROW_BYTES + rates["receipts"] * RECEIPT_ROW_BYTES
    need_gb = DISK_SLACK * PACK_DAYS * 86_400 * per_s / 1e9
    if (free := _free_gb(run.ch)) < need_gb:
        return f"{free:,.0f} GB free, under the {need_gb:,.0f} GB the history needs"
    return ""


def seed_history(g: Gov) -> dict[str, Any]:
    """92 days of audit rows, each built by the writer so its hash holds, and receipts
    cloned in SQL, at the planned rates, before the first sealing pass."""
    rates = planned_rates(g.plan)
    span = PACK_DAYS * 86_400 - 3_600
    now = datetime.now(UTC)
    templates = g.sql(
        "SELECT event_type, namespace, actor, subject FROM loom.audit_log "
        "WHERE org = {org:String} ORDER BY ts DESC LIMIT {n:UInt32}",
        {"org": ds.ORG, "n": AUDIT_TEMPLATES},
        step="history",
    )
    if not templates:
        raise Halt("history: the bench org has no audit rows to draw templates from")
    total = int(rates["audit"] * span)
    written = 0
    while written < total:
        batch = []
        for i in range(written, min(total, written + AUDIT_BATCH)):
            event, ns, actor, subject = templates[i % len(templates)]
            ts = now - timedelta(seconds=3_600 + span * (total - i) / total)
            batch.append(
                audit_row(
                    str(event),
                    ds.ORG,
                    str(ns),
                    str(actor),
                    _subject(subject),
                    request_id=f"class-seed-history-{i}",
                    ts=ts,
                    consumer="bench",
                )
            )
        g.run.ch.insert(
            "audit_log",
            [list(r.values()) for r in batch],
            column_names=list(batch[0]),
            database="loom",
            settings=comment("governance", "history"),
        )
        written += len(batch)
        progress("governance", "history", f"{written:,} of {total:,} audit rows")
    receipts = clone_receipts(g, "history", int(rates["receipts"] * span), span)
    return {"audit_rows": written, "receipt_rows": receipts}


def _subject(stored: Any) -> Any:
    try:
        return json.loads(stored) if isinstance(stored, str) else stored
    except ValueError:
        return stored


def clone_receipts(g: Gov, seed: str, total: int, span: int, *, user: str = "") -> int:
    """`total` receipts in each receipt store, cloned from the latest 1,000 over `span`
    seconds; the rows written to the shared store."""
    written = 0
    for table in RECEIPT_TABLES:
        templates = int(
            g.scalar(
                f"SELECT least(count(), 1000) FROM loom.{table} WHERE org = {{org:String}}",
                {"org": ds.ORG},
                step=seed,
            )
        )
        if not templates:
            continue
        per = max(1, total // templates)
        g.run.ch.command(
            receipts_clone_sql(table, user=bool(user)),
            parameters={
                "span_s": span,
                "total": per,
                "seed": seed,
                "org": ds.ORG,
                "per_template": per,
                **({"user": user} if user else {}),
            },
            settings={**comment("governance", seed), "max_execution_time": 0},
        )
        if table == RECEIPT_TABLES[0]:
            written = per * templates
    return written


def seed_user(g: Gov) -> str:
    """`u-gov` planted in three namespaces; '' when its export lists a row in every
    section it names, else the empty sections."""
    run = g.run
    for i in range(3):
        ns = f"gov-user-{i}"
        g.api.post("namespace.register", {"org": ds.ORG, "namespace": ns})
        erasure_compliance.plant(
            run.base_url, token_of(run.admin), ds.ORG, ns, dsc.AGENT, GOV_USER, g.canary_user
        )
    first = g.api.ok(
        "erasure.export",
        {"org": ds.ORG, "scope_type": "user_id", "scope_value": GOV_USER, "requester": REQUESTER},
    )
    empty = [k for k, n in (first.get("counts") or {}).items() if not n]
    return f"the user export lists nothing in {', '.join(empty)}" if empty else ""


def seed_export_user(g: Gov) -> dict[str, int]:
    """`u-export`'s ledger at 10 section limits of calls at `SEED_RATE`, and as many
    receipts, so the user export crosses its continuations."""
    run = g.run
    target = EXPORT_SECTION_FACTOR * SECTION_LIMIT

    async def calls() -> None:
        async with httpx.AsyncClient(base_url=run.base_url, timeout=60, headers=run.admin) as http:

            async def one(i: int) -> None:
                await _post(
                    http,
                    "/v1/memory.list",
                    {
                        "org": ds.ORG,
                        "namespace": "gov-user-0",
                        "agent": dsc.AGENT,
                        "user_id": EXPORT_USER,
                        "limit": 1,
                    },
                    request_id("governance", "u-export", i),
                )

            span = target / SEED_RATE
            await open_loop_at(schedule([(span, SEED_RATE)]), SEED_IN_FLIGHT, one, span_s=span)

    asyncio.run(calls())
    events = int(
        g.scalar(
            "SELECT count() FROM loom.agent_events "
            "WHERE org = {org:String} AND user_id = {u:String}",
            {"org": ds.ORG, "u": EXPORT_USER},
            step="u-export",
        )
    )
    if events < target:
        raise Halt(f"u-export: {events:,} ledger rows, under {target:,}")
    receipts = clone_receipts(g, "u-export", target, PACK_DAYS * 86_400 - 3_600, user=EXPORT_USER)
    return {"agent_events": events, "read_receipts": receipts}


def person_turn(i: int, canary: str, part: str) -> str:
    """One of the person's turns in item `i`: a decision sentence carrying the canary, or
    a later message the leg removes."""
    if part == "a":
        return (
            f"we decided to move the item {i} review to thursday and keep {canary} "
            f"as the marker for every follow up on item {i}"
        )
    return f"later on item {i} i will send the revised figures with {canary} attached before friday"


def transcript(
    i: int,
    title: str,
    speaker: tuple[str, str],
    canary: str,
    *,
    shared: bool,
    drop_b: bool = False,
    other_text: str = "",
) -> dict[str, Any]:
    """A `.transcript.json` meeting in which the person speaks twice, with another author
    between when `shared`; `drop_b` leaves the person's later message out."""
    name, email = speaker
    turns = [
        {
            "speaker": name,
            "speaker_email": email,
            "start": 0.0,
            "end": 9.0,
            "text": person_turn(i, canary, "a"),
        }
    ]
    if shared:
        turns.append(
            {
                "speaker": OTHER_NAME,
                "speaker_email": OTHER_EMAIL,
                "start": 10.0,
                "end": 19.0,
                "text": other_text or f"agreed on item {i}, the schedule holds for the team",
            }
        )
    if not drop_b:
        turns.append(
            {
                "speaker": name,
                "speaker_email": email,
                "start": 20.0,
                "end": 29.0,
                "text": person_turn(i, canary, "b"),
            }
        )
    participants = [{"name": name, "email": email}]
    if shared:
        participants.append({"name": OTHER_NAME, "email": OTHER_EMAIL})
    return {
        "title": title,
        "started_at": "2026-01-05T10:00:00Z",
        "participants": participants,
        "turns": turns,
    }


async def ingest_transcripts(
    run: dsc.ClassRun, files: Sequence[tuple[str, str, dict[str, Any]]], step: str
) -> int:
    """Each (namespace, address, transcript) uploaded and ingested; the ingests refused."""
    refused = 0
    async with httpx.AsyncClient(base_url=run.base_url, timeout=120, headers=run.admin) as http:

        async def one(i: int) -> None:
            nonlocal refused
            ns, uri, body = files[i]
            try:
                up = await http.post(
                    "/v1/knowledge.upload",
                    params={
                        "org": ds.ORG,
                        "namespace": ns,
                        "filename": f"item-{i}.transcript.json",
                    },
                    content=json.dumps(body).encode(),
                    headers={"X-Request-Id": request_id("governance", step, f"up-{i}")},
                )
                if up.status_code != 200:
                    refused += 1
                    return
                r = await http.post(
                    "/v1/knowledge.ingest",
                    json={
                        "org": ds.ORG,
                        "namespace": ns,
                        "upload_id": up.json()["upload_id"],
                        "source_uri": uri,
                    },
                    headers={"X-Request-Id": request_id("governance", step, f"in-{i}")},
                )
                refused += r.status_code != 200
            except httpx.HTTPError:
                refused += 1

        span = len(files) / SEED_RATE_WRITES
        await open_loop_at(schedule([(span, SEED_RATE_WRITES)]), SEED_IN_FLIGHT, one, span_s=span)
    return refused


def wait_rising(read: Callable[[], int], target: int, stall_s: float, poll_s: float = 60.0) -> int:
    """`read()` polled until it reaches `target` or stops rising for `stall_s`; its last
    value."""
    last, since = -1, time.monotonic()
    while True:
        now = read()
        if now >= target:
            return now
        if now > last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since > stall_s:
            return now
        time.sleep(poll_s)


async def write_all(
    run: dsc.ClassRun, token: str, calls: Sequence[tuple[str, dict[str, Any]]], step: str
) -> list[dict[str, Any] | None]:
    """Each (op, body) sent at `SEED_RATE_WRITES` under `token`: its answer, None when
    refused."""
    out: list[dict[str, Any] | None] = [None] * len(calls)
    async with httpx.AsyncClient(base_url=run.base_url, timeout=120) as http:

        async def one(i: int) -> None:
            op, body = calls[i]
            r = await _post_as(http, token, f"/v1/{op}", body, request_id("governance", step, i))
            if r is not None and r.status_code == 200:
                out[i] = dict(r.json())

        span = max(1.0, len(calls) / SEED_RATE_WRITES)
        await open_loop_at(schedule([(span, SEED_RATE_WRITES)]), SEED_IN_FLIGHT, one, span_s=span)
    return out


def derived_text(i: int, item: int, canary: str, basis: str) -> str:
    """A derived row's text: naming the person with the canary, or quoting a run of
    their words."""
    if basis == "names":
        return f"Follow up with {PERSON_NAME} on note {i}; tracking tag {canary}."
    return f"Summary {i}: " + person_turn(item, canary, "a")


def seed_person(g: Gov) -> dict[str, Any]:
    """The person's items, the derived rows of every kind built from them, the second
    person's items and the added memories."""
    run = g.run
    names = [PERSON_MAIN_NS, *(PERSON_NS.format(i) for i in range(PERSON_NAMESPACES))]
    derived_ns = [DERIVED_NS.format(i) for i in range(DERIVED_NAMESPACES)]
    for ns in [*names, *derived_ns, ADDED_NS, SECOND_NS]:
        g.api.post("namespace.register", {"org": ds.ORG, "namespace": ns})
    files: list[tuple[str, str, dict[str, Any]]] = []
    n = 0
    for ns in names:
        for _j in range(PERSON_ITEMS_ONE_NS if ns == PERSON_MAIN_NS else PERSON_ITEMS_EACH_NS):
            uri = f"meetings/item-{n}"
            shared = (n % 10) < PERSON_SHARED_SHARE * 10
            files.append(
                (
                    ns,
                    uri,
                    transcript(
                        n, f"Item {n} review", (PERSON_NAME, PERSON_EMAIL), g.canary, shared=shared
                    ),
                )
            )
            g.items.setdefault(ns, []).append(uri)
            if shared:
                g.shared.add(f"{ns}/{uri}")
            n += 1
    for k in range(EDITED_DESCRIPTIONS):
        uri = f"changes/request-{k}"
        files.append(
            (
                SECOND_NS,
                uri,
                transcript(
                    k, f"Change request {k}", (SECOND_NAME, SECOND_EMAIL), g.canary2, shared=True
                ),
            )
        )
        g.second.append((SECOND_NS, uri))
    refused = asyncio.run(ingest_transcripts(run, files, "person-items"))
    held = wait_rising(
        lambda: int(
            g.scalar(
                "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
                "AND startsWith(namespace, 'gov-') AND (startsWith(source_uri, 'meetings/') "
                "OR startsWith(source_uri, 'changes/'))",
                {"org": ds.ORG},
                step="person-items",
            )
        ),
        len(files),
        INGEST_STALL_S,
    )
    if held < len(files):
        raise Halt(f"person: {held:,} of {len(files):,} items stored ({refused} refused)")
    flat = [(ns, uri, int(uri.rsplit("-", 1)[1])) for ns, uris in g.items.items() for uri in uris]
    removed_items = [f for f in flat if f"{f[0]}/{f[1]}" in g.shared][:REMOVED_MESSAGES]
    bot = mint_token("bench-governance-bot", [*names, *derived_ns, ADDED_NS], "writer")
    memories: list[tuple[str, dict[str, Any]]] = []
    links: list[tuple[str, dict[str, Any]]] = []
    docs: list[tuple[str, dict[str, Any]]] = []
    plan: list[tuple[str, str, int]] = []  # (namespace, basis, item index into flat)
    for i in range(PERSON_DERIVED_ROWS):
        ns = derived_ns[0] if i < DERIVED_ONE_KIND_ONE_NS else derived_ns[i % len(derived_ns)]
        plan.append((ns, "names" if i % 2 == 0 else "quotes", i % len(flat)))
    for i, (ns, basis, item) in enumerate(plan):
        src_ns, src_uri, idx = flat[item]
        key = f"derived/memory-{i}"
        memories.append(
            (
                "memory.set",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "memory_key": key,
                    "value": derived_text(i, idx, g.canary, basis),
                },
            )
        )
        links.append(
            (
                "memory.link",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "from_key": key,
                    "to_key": src_uri,
                    "relation": "derived_from",
                },
            )
        )
        docs.append(
            (
                "knowledge.add",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "source_uri": f"derived/doc-{i}",
                    "title": f"Derived note {i}",
                    "content": derived_text(i, idx, g.canary, basis),
                    "derived_from": [{"namespace": src_ns, "source_uri": src_uri, "revision": 1}],
                },
            )
        )
        if basis == "quotes" and len(g.cleared) < REVISED_DERIVED_OUTSIDE + REVISED_DERIVED_CLEARED:
            g.cleared.append((ns, key, derived_text(i, idx, g.canary, basis)))
    for k, (_src_ns, src_uri, idx) in enumerate(removed_items[:QUOTES_ONLY_REMOVED]):
        key = f"derived/quotes-removed-{k}"
        ns = derived_ns[k % len(derived_ns)]
        memories.append(
            (
                "memory.set",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "memory_key": key,
                    "value": "Quoted: " + person_turn(idx, g.canary, "b"),
                },
            )
        )
        links.append(
            (
                "memory.link",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "from_key": key,
                    "to_key": src_uri,
                    "relation": "derived_from",
                },
            )
        )
    written = asyncio.run(write_all(run, token_of(run.admin), memories, "derived-memories"))
    asyncio.run(write_all(run, token_of(run.admin), links, "derived-links"))
    asyncio.run(write_all(run, token_of(run.admin), docs, "derived-documents"))
    shadows = seed_shadow_rows(g, bot, plan, flat)
    added = [
        (
            "memory.set",
            {
                "org": ds.ORG,
                "namespace": ADDED_NS,
                "agent": dsc.AGENT,
                "memory_key": f"added/{i}",
                "value": f"Reach {PERSON_EMAIL} about the item {i} notes.",
            },
        )
        for i in range(ADDED_ROWS_ONE_NS)
    ]
    for answer in asyncio.run(write_all(run, token_of(run.admin), added, "added")):
        if answer and answer.get("memory_id"):
            g.added.append(f"{ADDED_NS}/{answer['memory_id']}")
    decisions = wait_rising(
        lambda: decision_rows(g, [u for _ns, u, _i in flat]), PERSON_DERIVED_ROWS, DECISIONS_STALL_S
    )
    g.removed = [(ns, uri, person_turn(idx, g.canary, "b")) for ns, uri, idx in removed_items]
    return {
        "items": len(flat),
        "namespaces": len(names),
        "shared_share": round(len(g.shared) / max(1, len(flat)), 3),
        "memories": sum(1 for w in written if w),
        "shadow_rows": shadows,
        "decisions": decisions,
        "added": len(g.added),
        "refused_ingests": refused,
    }


def seed_shadow_rows(
    g: Gov, bot: str, plan: Sequence[tuple[str, str, int]], flat: Sequence[tuple[str, str, int]]
) -> int:
    """Derived rows the bot writes after reading their item's namespace, which the server
    stores in the target's derived shadow; the rows stored there."""
    reader = Api(g.run.base_url, bot)
    try:
        for ns in sorted({flat[item][0] for _t, _b, item in plan}):
            reader.post(
                "knowledge.search",
                search_body(ns, "review"),
                request_id("governance", "shadow-read", ns),
            )
    finally:
        reader.close()
    calls: list[tuple[str, dict[str, Any]]] = []
    for i, (ns, basis, item) in enumerate(plan):
        _src_ns, src_uri, idx = flat[item]
        key = f"derived/shadow-{i}"
        calls.append(
            (
                "memory.set",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "memory_key": key,
                    "value": derived_text(i, idx, g.canary, basis),
                },
            )
        )
        calls.append(
            (
                "memory.link",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "from_key": key,
                    "to_key": src_uri,
                    "relation": "derived_from",
                },
            )
        )
    asyncio.run(write_all(g.run, bot, calls, "derived-shadows"))
    return int(
        g.scalar(
            "SELECT count() FROM loom.memory FINAL WHERE org = {org:String} "
            "AND match(namespace, {shadow:String}) AND startsWith(memory_key, 'derived/shadow-')",
            {"org": ds.ORG, "shadow": SHADOW_RE},
            step="derived-shadows",
        )
    )


def decision_rows(g: Gov, items: Sequence[str]) -> int:
    return int(
        g.scalar(
            "SELECT uniqExact(memory_key) FROM loom.decision_sources FINAL "
            "WHERE org = {org:String} AND state IN ('live', 'kept') "
            "AND has({items:Array(String)}, source_uri)",
            {"org": ds.ORG, "items": list(items)},
            step="decisions",
        )
    )


# --- the governance leg: erasures ---------------------------------------------------------


def wait_erasure(g: Gov, erasure_id: str, name: str) -> tuple[dict[str, Any], float]:
    """`erasure.status` polled every `STATUS_POLL_S` beside the mix, each
    `WINDOW_S` window judged, until it is terminal or past `ERASURE_DEADLINE_S`."""
    t0 = time.time()
    last: dict[str, Any] = {}
    n = 0
    while time.time() - t0 <= ERASURE_DEADLINE_S:

        async def poll() -> dict[str, Any]:
            got: dict[str, Any] = {}
            end = time.time() + WINDOW_S
            while time.time() < end:
                r = await asyncio.to_thread(
                    g.api.post, "erasure.status", {"org": ds.ORG, "erasure_id": erasure_id}
                )
                if r.status_code == 200:
                    got = dict(r.json())
                    if got.get("status") in ("completed", "failed"):
                        return got
                await asyncio.sleep(STATUS_POLL_S)
            return got

        window, last = beside_mix(g.run, f"{name}-{n}", WINDOW_S, poll)
        judge_window(g.leg, window)
        n += 1
        if last.get("status") in ("completed", "failed"):
            break
    return last, time.time() - t0


def request_erasure(g: Gov, body: Mapping[str, Any], step: str) -> tuple[int, dict[str, Any]]:
    r = g.api.post(
        "erasure.request",
        {"org": ds.ORG, "requester": REQUESTER, **body},
        request_id("governance", step),
    )
    return r.status_code, _json(r)


def doc_canary_hits(g: Gov, canary: str) -> dict[tuple[str, str], int]:
    """Every stored version of a document or chunk holding the canary, by document."""
    out: Counter[tuple[str, str]] = Counter()
    for table in sorted(DOC_TABLES):
        for ns, uri, n in g.sql(
            f"SELECT namespace, source_uri, count() FROM loom.{table} WHERE org = {{org:String}} "
            "AND positionCaseInsensitive(content, {tok:String}) > 0 GROUP BY namespace, source_uri",
            {"org": ds.ORG, "tok": canary},
            step="residue",
        ):
            out[(str(ns), str(uri))] += int(n)
    return dict(out)


def held_documents(g: Gov, erasure_ids: Sequence[str]) -> set[tuple[str, str]]:
    """The documents the erasures recorded as held: the set their residue check skips."""
    rows = g.sql(
        "SELECT namespace, key FROM loom.speaker_erasure_items FINAL WHERE org = {org:String} "
        "AND has({ids:Array(String)}, toString(erasure_id)) AND kind = 'held'",
        {"org": ds.ORG, "ids": list(erasure_ids)},
        step="residue",
    )
    return {(str(a), str(b)) for a, b in rows}


def canary_residue(g: Gov, canary: str, erasure_ids: Sequence[str]) -> dict[str, Any]:
    """The independent scan: every census table without FINAL, documents held by the
    erasure skipped and counted held."""
    kw = ch_kwargs(g.run.env)
    scheme = "https" if kw["port"] in (443, 8443) else "http"
    report = erasure_compliance.scan(
        f"{scheme}://{kw['host']}:{kw['port']}", kw["username"], kw["password"], canary
    )
    other = sum(h.rows for h in report.unexpected if h.table not in DOC_TABLES)
    residue, held = split_residue(doc_canary_hits(g, canary), held_documents(g, erasure_ids))
    return {
        "residue": other + residue,
        "held": held,
        "tables": sorted({h.table for h in report.unexpected}),
        "census_gaps": report.census_gaps,
    }


def erase_and_check(g: Gov, name: str, body: Mapping[str, Any], canary: str = "") -> dict[str, Any]:
    """One erasure requested and followed to its end, then its residue scanned."""
    status, answer = request_erasure(g, body, name)
    if status != 200:
        g.leg.miss(f"{name}: erasure.request answered {status}")
        return {"status": status}
    erasure_id = str(answer["erasure_id"])
    g.erasures.append(erasure_id)
    final, wall = wait_erasure(g, erasure_id, name)
    g.leg.check(name, erasure_misses(final, wall))
    out = {"erasure_id": erasure_id, "wall_s": round(wall, 1), "status": final.get("status")}
    out["copies"] = {c.get("store"): c.get("residue") for c in final.get("copies_reached") or []}
    if canary:
        scanned = canary_residue(g, canary, [erasure_id])
        out["scan"] = scanned
        if scanned["residue"] or scanned["census_gaps"]:
            g.leg.miss(f"{name}: the canary scan finds {scanned['residue']} rows")
    return out


def org_namespaces(g: Gov) -> list[str]:
    """Every namespace of the org, as `namespace.list` pages them."""
    out: list[str] = []
    cursor = None
    while True:
        body: dict[str, Any] = {"org": ds.ORG, "limit": 2000}
        if cursor:
            body["cursor"] = cursor
        page = g.api.ok("namespace.list", body)
        out += [str(r["namespace"]) for r in page.get("rows") or []]
        cursor = page.get("next_cursor")
        if not cursor:
            return out


def discussion_namespaces(g: Gov) -> set[str]:
    """The namespaces whose documents an org-wide preview searches."""
    from server.knowledge.domain.discussion import TURN_MAPPED_DOC_SQL

    return {
        str(r[0])
        for r in g.sql(
            "SELECT DISTINCT namespace FROM loom.documents "
            f"WHERE org = {{org:String}} AND {TURN_MAPPED_DOC_SQL}",
            {"org": ds.ORG},
            step="previews",
        )
    }


def identifier_search(g: Gov) -> dict[str, Any]:
    """The shipped identifier search over every namespace of the requester's view, before
    the first preview: its hits are in rows.json."""
    search_commands = sdk().search_commands
    script = g.tmp / "search.sh"
    script.write_text(search_commands([PERSON_EMAIL]), encoding="utf-8")
    t0 = time.time()
    try:
        done = subprocess.run(
            ["sh", str(script)],
            cwd=g.tmp,
            env=g.env(),
            capture_output=True,
            text=True,
            timeout=SEARCH_DEADLINE_S * 2,
            check=False,
        )
        code = done.returncode
    except subprocess.TimeoutExpired:
        code = -1
    wall = time.time() - t0
    found: set[str] = set()
    hits = 0
    rows_file = g.tmp / "rows.json"
    for line in rows_file.read_text(encoding="utf-8").splitlines() if rows_file.exists() else []:
        page = json.loads(line)
        for r in page.get("entries") or page.get("lines") or []:
            hits += 1
            if r.get("memory_id"):
                found.add(f"{r.get('namespace') or ADDED_NS}/{r['memory_id']}")
    g.leg.check("identifier search", identifier_misses(code, wall, found, g.added))
    return {"wall_s": round(wall, 1), "hits": hits, "exit": code}


def previews(g: Gov) -> list[Path]:
    """The org-wide previews: the first with the identifier search's rows added, each
    later one over the namespaces the one before left unchecked, until none is left."""
    bound, source = preview_bound(g.plan, g.run.cls)
    limit = int(g.run.setting(ORG_PREVIEW_SETTING))
    namespaces = org_namespaces(g)
    if why := namespace_limit_miss(len(namespaces), limit):
        raise Halt(why)
    saved: list[Path] = []
    t0 = time.time()
    flags = ["--all-namespaces"]
    while True:
        path = g.tmp / f"preview-{len(saved)}.json"
        done = g.cli(
            "erasure",
            "speaker",
            "preview",
            *flags,
            "--email",
            PERSON_EMAIL,
            "--add-rows",
            "rows.json",
            "--save",
            path.name,
            "--json",
            timeout=PREVIEW_DEADLINE_S * 2,
        )
        if done.returncode != 0:
            raise Halt(f"preview {len(saved)}: exit {done.returncode}: {done.stderr[-300:]}")
        saved.append(path)
        answer = json.loads(path.read_text(encoding="utf-8"))["answer"]
        if not answer.get("unchecked_namespaces"):
            break
        flags = ["--unchecked-from", path.name]
    preview_s = time.time() - t0
    answers = [json.loads(p.read_text(encoding="utf-8"))["answer"] for p in saved]
    g.leg.check("previews", coverage_misses(answers, discussion_namespaces(g)))
    g.leg.check("previews", cap_misses(answers))
    g.leg.check("previews", added_misses(answers, g.added))
    if why := preview_time_miss(preview_s, bound):
        g.leg.miss(why)
    g.leg.keep("person.previews", len(saved))
    g.leg.keep("preview_s", round(preview_s, 1))
    g.leg.keep("preview_bound_s", {"seconds": bound, "source": source})
    return saved


def reingest(g: Gov, changes: Sequence[tuple[str, str, dict[str, Any]]], step: str) -> None:
    if refused := asyncio.run(ingest_transcripts(g.run, changes, step)):
        g.leg.miss(f"{step}: {refused} revisions refused")


def changes_before_confirm(g: Gov) -> dict[str, str]:
    """Items revised by other authors outside the person's passages, quoting rows revised
    outside the quote and cleared of it, and previewed messages removed; the receipt
    status each removed message must read."""
    shared = [s.split("/", 1) for s in sorted(g.shared)]
    removed = {(ns, uri) for ns, uri, _m in g.removed}
    revised = [
        (
            ns,
            uri,
            transcript(
                int(uri.rsplit("-", 1)[1]),
                "revised",
                (PERSON_NAME, PERSON_EMAIL),
                g.canary,
                shared=True,
                other_text="the schedule moved; the team agreed on a new date",
            ),
        )
        for ns, uri in shared
        if (ns, uri) not in removed
    ][:REVISED_ITEMS]
    reingest(g, revised, "revise-items")
    calls = []
    for k, (ns, key, quoted) in enumerate(g.cleared):
        # The first rows keep the quote and change around it; the rest drop it.
        value = (
            f"{quoted} Follow up booked for next week."
            if k < REVISED_DERIVED_OUTSIDE
            else "A planning note with no quote in it."
        )
        calls.append(
            (
                "memory.set",
                {
                    "org": ds.ORG,
                    "namespace": ns,
                    "agent": dsc.AGENT,
                    "memory_key": key,
                    "value": value,
                },
            )
        )
    asyncio.run(write_all(g.run, token_of(g.run.admin), calls, "revise-derived"))
    g.cleared = g.cleared[REVISED_DERIVED_OUTSIDE:]
    dropped = [
        (
            ns,
            uri,
            transcript(
                int(uri.rsplit("-", 1)[1]),
                "item",
                (PERSON_NAME, PERSON_EMAIL),
                g.canary,
                shared=True,
                drop_b=True,
            ),
        )
        for ns, uri, _m in g.removed
    ]
    reingest(g, dropped, "remove-messages")
    expected: dict[str, str] = {}
    for ns, uri, message in g.removed:
        versions = [
            str(r[0])
            for r in g.sql(
                "SELECT content FROM loom.documents "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND source_uri = {uri:String}",
                {"org": ds.ORG, "ns": ns, "uri": uri},
                step="removed-scan",
            )
        ]
        expected[f"{ns}/{uri}"] = removed_status(message, versions)
    return expected


def speaker_exports(g: Gov, saved: Sequence[Path]) -> list[dict[str, Any]]:
    """Each preview's export before its confirmation, paged into one file: every item,
    derived row and receipt once."""
    out = []
    for i, path in enumerate(saved):
        target = g.tmp / f"speaker-export-{i}.json"
        t0 = time.time()
        done = g.cli(
            "erasure",
            "speaker",
            "export",
            "--preview-file",
            path.name,
            "--out",
            target.name,
            "--json",
        )
        if done.returncode != 0:
            g.leg.miss(f"speaker export {i}: exit {done.returncode}")
            continue
        sections, counts = read_export_file(target)
        g.leg.check(f"speaker export {i}", export_misses(sections, counts))
        out.append(
            {"wall_s": round(time.time() - t0, 1), "bytes": target.stat().st_size, "rows": counts}
        )
    return out


def read_export_file(path: Path) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """An export file's sections and the rows its `counts` say each holds."""
    data = json.loads(path.read_text(encoding="utf-8"))
    sections = {
        k: v["rows"]
        for k, v in data.items()
        if isinstance(v, dict) and isinstance(v.get("rows"), list)
    }
    sections.update(
        {
            k: v
            for k, v in data.items()
            if isinstance(v, list) and k not in ("matched_ids", "unchecked")
        }
    )
    counts = {k: int(n) for k, n in (data.get("counts") or {}).items() if k in sections}
    return sections, counts


def confirm_previews(g: Gov, saved: Sequence[Path], expected: Mapping[str, str]) -> dict[str, Any]:
    """Each preview confirmed once with naming decisions; every receipt checked."""
    speaker_request_from_preview = sdk().speaker_request_from_preview

    t0 = time.time()
    receipts: list[dict[str, Any]] = []
    ids: list[str] = []
    for i, path in enumerate(saved):
        body = speaker_request_from_preview(
            json.loads(path.read_text(encoding="utf-8")),
            requester=REQUESTER,
            include_naming_decisions=True,
        )
        status, answer = request_erasure(g, body, f"confirm-{i}")
        g.leg.check(f"confirmation {i}", confirm_misses(status, answer))
        if status != 200:
            continue
        ids.append(str(answer["erasure_id"]))
        final, wall = wait_erasure(g, ids[-1], f"person-{i}")
        g.leg.check(f"confirmation {i}", erasure_misses(final, wall))
        g.leg.check(
            f"confirmation {i}", confirm_misses(200, final, str(final.get("failure_reason") or ""))
        )
        receipts.append(final)
    g.erasures += ids
    total = {
        "already_removed": sum(int(r.get("already_removed") or 0) for r in receipts),
        "documents_rewritten": sum(int(r.get("documents_rewritten") or 0) for r in receipts),
        "derived_erased": dict(
            sum((Counter(r.get("derived_erased") or {}) for r in receipts), Counter())
        ),
        "derived_scrubbed": dict(
            sum((Counter(r.get("derived_scrubbed") or {}) for r in receipts), Counter())
        ),
        "added_erased": dict(
            sum((Counter(r.get("added_erased") or {}) for r in receipts), Counter())
        ),
        "added_rows": [a for r in receipts for a in r.get("added_rows") or []],
        "found_after_preview": sum(int(r.get("found_after_preview") or 0) for r in receipts),
        "derived_outside_scope": sum(int(r.get("derived_outside_scope") or 0) for r in receipts),
        "decisions_outside_scope": sum(
            int(r.get("decisions_outside_scope") or 0) for r in receipts
        ),
    }
    statuses = Counter(expected.values())
    g.leg.check(
        "person receipts",
        receipt_misses(
            total,
            already_removed=statuses["already_removed"],
            erased_removed=statuses["erased"],
            # memories, documents and shadow rows, the cleared rows kept
            derived_floor=3 * PERSON_DERIVED_ROWS + QUOTES_ONLY_REMOVED - REVISED_DERIVED_CLEARED,
            cleared=len(g.cleared),
            added=len(g.added),
        ),
    )
    histories = {
        f"{ns}/{key}": g.api.ok(
            "memory.history",
            {"org": ds.ORG, "namespace": ns, "agent": dsc.AGENT, "memory_key": key},
        ).get("rows")
        for ns, key, _quoted in g.cleared
    }
    g.leg.check("person receipts", history_misses(histories, g.canary))
    scanned = canary_residue(g, g.canary, ids)
    if scanned["residue"] or scanned["census_gaps"]:
        g.leg.miss(f"person: the canary scan finds {scanned['residue']} rows")
    return {
        "confirmations": len(ids),
        "confirm_s": round(time.time() - t0, 1),
        **{k: v for k, v in total.items() if k != "added_rows"},
        "scan": scanned,
    }


def second_person(g: Gov) -> dict[str, Any]:
    """The second person's preview, its descriptions edited on every sync interval by a
    bot, a confirmation refused as stale naming only them, then the CLI's preview from
    it and its erase."""
    path = g.tmp / "second.json"
    done = g.cli(
        "erasure",
        "speaker",
        "preview",
        "--namespace",
        SECOND_NS,
        "--email",
        SECOND_EMAIL,
        "--save",
        path.name,
        "--json",
    )
    if done.returncode != 0:
        raise Halt(f"second preview: exit {done.returncode}")
    speaker_request_from_preview = sdk().speaker_request_from_preview

    edited = set(g.second)
    edits = [
        (
            ns,
            uri,
            transcript(
                k,
                f"Change request {k}",
                (SECOND_NAME, SECOND_EMAIL),
                g.canary2 + f" edit {int(time.time())}",
                shared=True,
            ),
        )
        for k, (ns, uri) in enumerate(g.second)
    ]
    reingest(g, edits, "second-edits")
    body = speaker_request_from_preview(
        json.loads(path.read_text(encoding="utf-8")),
        requester=REQUESTER,
        include_naming_decisions=True,
    )
    status, answer = request_erasure(g, body, "second-confirm")
    g.leg.check("second erasure", stale_refusal_misses(status, answer, edited))
    t0 = time.time()
    fresh = "second-again.json"
    again = g.cli(
        "erasure", "speaker", "preview", "--from-preview", path.name, "--save", fresh, "--json"
    )
    erased = g.cli(
        "erasure",
        "speaker",
        "erase",
        "--preview-file",
        fresh,
        "--confirm",
        "erase",
        "--delete-naming-decisions",
    )
    wall = time.time() - t0
    if again.returncode != 0 or erased.returncode != 0:
        g.leg.miss(
            f"second erasure: preview exit {again.returncode}, erase exit {erased.returncode}"
        )
    if wall > ERASURE_DEADLINE_S:
        g.leg.miss(f"second erasure took {wall:.0f} s")
    return {"refused": status != 200, "refusal": refusal_of(answer)[0], "wall_s": round(wall, 1)}


def largest_collection(g: Gov, measured_receipts: float) -> dict[str, Any]:
    """The largest collection exported by the CLI into one file, receipts seeded at the
    run's receipt rate included, then erased."""
    run = g.run
    ns = run.scope("documents", run.size.largest)
    seeded = int(measured_receipts * PACK_DAYS * 86_400)
    if seeded:
        per = max(1, seeded // 1000)
        g.run.ch.command(
            receipts_clone_sql("read_receipts", namespace=True),
            parameters={
                "span_s": PACK_DAYS * 86_400 - 3_600,
                "total": per,
                "seed": "largest",
                "org": ds.ORG,
                "per_template": per,
                "ns": ns,
            },
            settings={**comment("governance", "largest"), "max_execution_time": 0},
        )
    target = g.tmp / "largest-export.json"
    t0 = time.time()
    done = g.cli("erasure", "export", "--namespace", ns, "--out", target.name, "--json")
    out: dict[str, Any] = {"namespace": ns, "export_s": round(time.time() - t0, 1)}
    if done.returncode != 0:
        g.leg.miss(f"largest export: exit {done.returncode}")
    else:
        sections, counts = read_export_file(target)
        receipts = int(
            g.scalar(
                "SELECT count() FROM loom.read_receipts "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                {"org": ds.ORG, "ns": ns},
                step="largest",
            )
        )
        g.leg.check(
            "largest export", export_misses(sections, {**counts, "read_receipts": receipts})
        )
        out.update(bytes=target.stat().st_size, rows=counts)
    out["erasure"] = erase_and_check(g, "largest", {"scope_type": "namespace", "scope_value": ns})
    return out


def export_pages(api: Api, first: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Every row of every section of an export, each section's `next` followed with the
    cursor of the call before as `last_cursor`."""
    out = {
        k: list(v["rows"])
        for k, v in first.items()
        if isinstance(v, dict) and isinstance(v.get("rows"), list)
    }
    last = ""
    for name in list(out):
        call = (first.get(name) or {}).get("next")
        while call:
            body = {"org": ds.ORG, **call["arguments"], **({"last_cursor": last} if last else {})}
            page = api.ok(f"{call['op']}", body)
            last = str(call["arguments"].get("cursor") or "")
            section = page.get(name) or {}
            out[name] += list(section.get("rows") or [])
            call = section.get("next")
    return out


def user_export(g: Gov) -> dict[str, Any]:
    """The user export paged by continuation: no receipt and no ledger row twice, and
    every one the store holds for the user."""
    t0 = time.time()
    first = g.api.ok(
        "erasure.export",
        {
            "org": ds.ORG,
            "scope_type": "user_id",
            "scope_value": EXPORT_USER,
            "requester": REQUESTER,
        },
    )
    sections = export_pages(g.api, first)
    expected = {
        "agent_events": int(
            g.scalar(
                "SELECT count() FROM loom.agent_events "
                "WHERE org = {org:String} AND user_id = {u:String}",
                {"org": ds.ORG, "u": EXPORT_USER},
                step="user-export",
            )
        ),
        "read_receipts": int(
            g.scalar(
                "SELECT count() FROM loom.read_receipts "
                "WHERE org = {org:String} AND user_id = {u:String}",
                {"org": ds.ORG, "u": EXPORT_USER},
                step="user-export",
            )
        ),
    }
    g.leg.check("user export", export_misses({k: sections.get(k, []) for k in expected}, expected))
    return {
        "wall_s": round(time.time() - t0, 1),
        "rows": {k: len(v) for k, v in sections.items()},
        "bytes": len(json.dumps(sections, default=str)),
    }


def pack(g: Gov) -> dict[str, Any]:
    """The 92-day pack: under the cap, verified, and unchanged by idle namespaces."""
    until = datetime.now(UTC).replace(microsecond=0)
    since = until - timedelta(days=PACK_DAYS)
    window = ("--from", since.isoformat(), "--to", until.isoformat())

    def export(name: str) -> list[dict[str, Any]]:
        done = g.cli("compliance", "export", *window, "--out", name, "--json")
        if done.returncode != 0:
            raise Halt(f"compliance export: exit {done.returncode}: {done.stderr[-300:]}")
        import zipfile

        with zipfile.ZipFile(g.tmp / name) as z:
            return list(json.loads(z.read("manifest.json")).get("files") or [])

    files = export("pack.zip")
    verified = g.cli("compliance", "verify", "pack.zip").returncode
    if verified != 0:
        g.leg.miss(f"the pack does not verify (exit {verified})")
    for i in range(IDLE_NAMESPACES):
        g.api.post("namespace.register", {"org": ds.ORG, "namespace": IDLE_NS.format(i)})
    again = export("pack-again.zip")
    cap = int(g.run.setting(EXPORT_CAP_SETTING))
    misses = pack_misses(files, again, cap)
    g.leg.check("pack", misses)
    return {
        "bytes": {str(f.get("name")): int(f.get("bytes") or 0) for f in files},
        "verify_exit": verified,
        "idle_unchanged": not any("idle" in m for m in misses),
    }


def sample_verifier(g: Gov, stop: Any) -> None:
    """The audit verifier's state every `STATUS_POLL_S` until `stop` is set."""
    from server.observability.otel_probes import _probe_state

    while not stop.is_set():
        try:
            with g.run.http() as http:
                rows = http.get("/v1/admin/workers.status").json().get("workers") or {}
            row = rows.get("audit_verifier") or {}
            state = _probe_state()
            g.samples.append(
                VerifierSample(
                    at=time.time(),
                    behind=bool((row.get("last_outcome") or {}).get("behind")),
                    last_duration_s=(row.get("last_duration_ms") or 0) / 1000,
                    lag_windows=int(state.get("audit_checkpoint_lag_windows") or 0),
                    open_since=int(state.get("audit_verify_open_since") or 0),
                )
            )
        except Exception as e:  # noqa: BLE001 — a missed sample must not stop the leg
            print(f"governance verifier: sample failed: {type(e).__name__}", flush=True)
        stop.wait(STATUS_POLL_S)


def verify_chain(g: Gov) -> dict[str, Any]:
    """The operator's chain verification over the pack's days: it must pass; its time
    is advisory."""
    until = datetime.now(UTC).replace(microsecond=0)
    t0 = time.time()
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "server.cli",
            "compliance",
            "verify-chain",
            "--from",
            (until - timedelta(days=PACK_DAYS)).isoformat(),
            "--to",
            until.isoformat(),
            "--json",
        ],
        env={**os.environ, **g.run.env},
        capture_output=True,
        text=True,
        timeout=ERASURE_DEADLINE_S,
        check=False,
    )
    if done.returncode != 0:
        g.leg.miss(f"verify-chain exit {done.returncode}")
    return {"exit": done.returncode, "advisory_s": round(time.time() - t0, 1)}


def measured_rates(g: Gov, since: float, until: float) -> dict[str, float]:
    """The bench org's audit and receipt rows a second over the leg, seeded rows left out."""
    span = max(1.0, until - since)
    params = {"org": ds.ORG, "a": int(since), "b": int(until)}
    out = {}
    for key, table in (("audit", "audit_log"), ("receipts", "read_receipts")):
        n = g.scalar(
            f"SELECT count() FROM loom.{table} WHERE org = {{org:String}} "
            "AND ts >= toDateTime({a:UInt32}) AND ts < toDateTime({b:UInt32}) "
            "AND NOT startsWith(request_id, 'class-seed-')",
            params,
            step="rates",
        )
        out[key] = round(int(n) / span, 3)
    return out


def governance(run: dsc.ClassRun, put: dsc.Put) -> None:
    import tempfile
    import threading

    leg = Leg("governance", run)
    plan = json.loads(run.plan_rates.read_text(encoding="utf-8")) if run.plan_rates else {}
    with tempfile.TemporaryDirectory(prefix="class-governance-") as tmp:
        g = Gov(leg, admin_api(run), plan, Path(tmp))
        stop = threading.Event()
        sampler = threading.Thread(target=sample_verifier, args=(g, stop), daemon=True)
        try:
            need_load(run)
            if why := gov_withheld(g):
                leg.withheld = why
                put("leg", leg.row())
                return
            leg.keep("history", seed_history(g))
            if why := seed_user(g):
                leg.withheld = why
                put("leg", leg.row())
                return
            seeded = seed_export_user(g)
            leg.keep("u_export_seed", seeded)
            person = seed_person(g)
            leg.keep("person.seed", person)
            if person["decisions"] < PERSON_DERIVED_ROWS:
                leg.withheld = (
                    f"the extractor wrote {person['decisions']:,} decisions, "
                    f"under {PERSON_DERIVED_ROWS:,}"
                )
                put("leg", leg.row())
                return
            run.charge()
            t_mix = time.time()
            sampler.start()
            leg.keep(
                "erasures.user",
                erase_and_check(
                    g, "user", {"scope_type": "user_id", "scope_value": GOV_USER}, g.canary_user
                ),
            )
            leg.keep("identifier_search", identifier_search(g))
            saved = previews(g)
            expected = changes_before_confirm(g)
            leg.keep("person.exports", speaker_exports(g, saved))
            leg.keep("person.confirm", confirm_previews(g, saved, expected))
            leg.keep("person.second", second_person(g))
            rates = measured_rates(g, t_mix, time.time())
            leg.keep("rates", rates)
            leg.keep("user_export", user_export(g))
            leg.keep("pack", pack(g))
            leg.keep("verify_chain", verify_chain(g))
            leg.keep("erasures.largest", largest_collection(g, rates["receipts"]))
            stop.set()
            sampler.join(timeout=STATUS_POLL_S * 2)
            interval = float(run.setting(VERIFIER_INTERVAL_SETTING))
            leg.check("verifier", verifier_misses(g.samples, interval))
            leg.keep(
                "verifier",
                {
                    "samples": len(g.samples),
                    "lag_max": max((s.lag_windows for s in g.samples), default=0),
                    "pass_max_s": max((s.last_duration_s or 0 for s in g.samples), default=0),
                },
            )
            if why := rate_unresolved(rates, planned_rates(plan)):
                leg.unresolved.append(why)
        except dsc.NotBuilt as e:
            leg.withheld = str(e)
        except Halt as e:
            leg.miss(str(e))
        finally:
            stop.set()
            g.api.close()
    put("leg", leg.row())


# --- the shape file check -----------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Check a shape file offline, before a run: exit 0 and its summary, or 2 and the
    field it refuses."""
    import argparse

    p = argparse.ArgumentParser(description="Check the failover leg's shape file offline.")
    p.add_argument("shape_file", type=Path)
    args = p.parse_args(argv)
    try:
        shape = read_shape(args.shape_file)
    except ShapeRefused as e:
        print(f"shape refused: {e}", file=sys.stderr)
        return 2
    print(
        f"{shape.name}: {shape.kind}, {shape.authority} authority, {len(shape.servers)} servers, "
        f"{len(shape.source_workers)} source workers, {len(shape.replicas)} replicas in "
        f"{len({r.zone for r in shape.replicas})} zones, {len(shape.keepers)} Keeper nodes"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
