"""The governance journal under load, on each store (`slow`: the nightly workflow runs it
with LOOM_GOVERNANCE_JOURNAL_LOAD_S=600, and it skips without that setting):

- the outbox takes RATE changes a second for the run's length;
- two drainer processes (`tests/integration/_journal_drainer.py`) take the journal's lease
  in turn: one under `faketime` SKEW_S seconds behind the store's clock, the other reading
  ClickHouse's second replica, whose fetches of the outbox stop for longer than the write
  margin, so that its hold-back is the replica's delay;
- then each outbox row is in the journal once, `loom governance-journal export` verifies
  the chain, each note's `prev` is the hash of the note before and its `appended_at` never
  decreases, no change of the run waited longer than `LoomGovernanceJournalFailing`'s
  threshold for its append, no reading a drainer took is above that threshold, and
  ClickHouse ran no mutation or lightweight DELETE on the outbox.

On the document bucket (`two_replica_shape`, with an object-lock bucket of its own on
LOOM_TEST_S3_ENDPOINT) the outbox is ClickHouse's. In Postgres (`two_replica_shape_pg`) the
outbox and the journal are Postgres's, and no replica is behind.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import os
import shutil
import statistics
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from server.core import governance_journal_store as journal_store
from server.core import pg
from server.core.store import governance_outbox as outbox
from tests.integration._journal_drainer import INTERVAL_S
from tests.integration._redact import redact
from tests.integration._replica_shapes import ReplicaStack

pytestmark = [
    pytest.mark.slow,
    pytest.mark.replicated_ch,
    pytest.mark.lite_differs("replicated tables need a replicated cluster; Lite is one node"),
    pytest.mark.skipif(
        not os.environ.get("LOOM_GOVERNANCE_JOURNAL_LOAD_S"),
        reason="set LOOM_GOVERNANCE_JOURNAL_LOAD_S to the seconds a store is loaded",
    ),
]

ROOT = Path(__file__).resolve().parents[2]
RATE = 12  # changes a second: three times a peak of a few removals a second
BATCH = 3  # changes an insert
SKEW_S = 2  # how far the skewed drainer's clock is behind
TAIL_S = 90.0  # the drainers run on after the last change, for its append
CATCH_UP_S = 30.0  # the second replica fetches again for this long between its stops
EXIT_S = 120.0  # past TAIL_S, for a drainer's last pass and exit
PREPARE_S = 300.0  # past the drainer's own wait for the audit key
EXPORT_S = 600.0
DRAINER = ("-m", "tests.integration._journal_drainer")
RULES = ROOT / "deploy" / "helm" / "loom" / "rules" / "governance.rules.yaml"
ALERT = "LoomGovernanceJournalFailing"
_MUTATIONS = (
    "SELECT count() FROM system.mutations"
    " WHERE database = {db:String} AND table = 'governance_outbox'"
)
_REMOVALS = (
    "SELECT count() FROM system.query_log WHERE event_time >= toDateTime({since:UInt32})"
    " AND query_kind IN ('Alter', 'Delete') AND has(tables, {table:String})"
    " AND positionCaseInsensitive(query, 'DROP PARTITION') = 0"
)

Insert = Callable[[list[dict[str, Any]]], Awaitable[None]]


@dataclass(frozen=True)
class _Drainer:
    name: str
    proc: asyncio.subprocess.Process
    out: Path  # its pass lines
    log: Path

    def passes(self) -> list[dict[str, Any]]:
        lines = self.out.read_text().splitlines()
        return [json.loads(line) for line in lines if line.startswith("{")]

    def tail(self) -> str:
        return redact(self.log.read_text(errors="replace")[-4000:])


@dataclass(frozen=True)
class _Run:
    started: datetime
    written: list[str]  # the record ids of the run's changes
    notes: list[bytes]  # the journal, as the export verified and wrote it
    passes: dict[str, list[dict[str, Any]]]  # each drainer's pass lines, by name
    stops: int  # how many times the second replica stopped fetching the outbox


def _env(env: Mapping[str, str]) -> dict[str, str]:
    """This process's environment under `env`, with the checkout importable."""
    return {
        **os.environ,
        **env,
        "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk/python")]),
    }


def _change() -> dict[str, Any]:
    """One outbox row, as a removal writes it."""
    record_id = uuid.uuid4()
    return {
        "record_id": record_id,
        "org": "acme",
        "namespace": "team",
        "kind": "memory.delete",
        "effect": "restrictive",
        "filed_on": "namespace",
        "change_id": f"load-{record_id.hex[:12]}",
        "actor": "alice@example.com",
        "config_generation": "",
        "body": json.dumps({"keys": ["fact/launch"]}),
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }


async def _write(insert: Insert, seconds: float) -> list[str]:
    """RATE changes a second for `seconds`, BATCH an insert; their record ids."""
    written: list[str] = []
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        rows = [_change() for _ in range(BATCH)]
        await insert(rows)
        written += [str(r["record_id"]) for r in rows]
        await asyncio.sleep(max(0.0, started + len(written) / RATE - time.monotonic()))
    return written


async def _lag(shape: ReplicaStack, until: float) -> int:
    """Stop the second replica's fetches of the outbox for longer than the write margin,
    CATCH_UP_S apart, until `until` (monotonic); how many times it stopped them."""
    stop_s = pg.write_margin().total_seconds() + CATCH_UP_S
    table = f"{shape.database}.governance_outbox"
    client = shape.client(1)
    stops = 0
    try:
        while time.monotonic() + stop_s < until:
            await asyncio.to_thread(client.command, f"SYSTEM STOP FETCHES {table}")
            stops += 1
            await asyncio.sleep(stop_s)
            await asyncio.to_thread(client.command, f"SYSTEM START FETCHES {table}")
            await asyncio.sleep(CATCH_UP_S)
    finally:
        client.command(f"SYSTEM START FETCHES {table}")
        client.close()
    return stops


async def _python(args: list[str], env: Mapping[str, str], within_s: float) -> None:
    """`python args` in the checkout under `env`, which must exit 0 within `within_s`."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        *args,
        env=_env(env),
        cwd=str(ROOT),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), within_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    assert proc.returncode == 0, redact(err.decode(errors="replace")[-2000:])


async def _start(name: str, argv: list[str], env: Mapping[str, str], tmp: Path) -> _Drainer:
    out, log = tmp / f"{name}.jsonl", tmp / f"{name}.log"
    with out.open("w") as stdout, log.open("w") as stderr:
        proc = await asyncio.create_subprocess_exec(
            *argv, env=_env(env), cwd=str(ROOT), stdout=stdout, stderr=stderr
        )
    return _Drainer(name, proc, out, log)


async def _run(
    shape: ReplicaStack, env: Mapping[str, str], seconds: float, tmp: Path, insert: Insert
) -> _Run:
    """Load the outbox for `seconds` with both drainers running, the second replica behind
    when the outbox is ClickHouse's; then export the journal."""
    assert shutil.which("faketime"), "the skewed drainer runs under faketime: install it"
    await _python([*DRAINER, "--prepare"], env, PREPARE_S)
    started = datetime.now(UTC)
    runs_for = ["--seconds", str(seconds + TAIL_S)]
    skewed = await _start(
        "skewed",
        ["faketime", "-f", f"-{SKEW_S}", sys.executable, *DRAINER, *runs_for],
        {**env, "FAKETIME_DONT_FAKE_MONOTONIC": "1"},
        tmp,
    )
    behind = await _start(
        "behind",
        [sys.executable, *DRAINER, *runs_for],
        {**env, "LOOM_CH_PORT": str(shape.ports[1])},
        tmp,
    )
    drainers = (skewed, behind)
    lagging = None if env.get("LOOM_STORAGE_AUTHORITY") == "postgres" else shape
    lag = asyncio.create_task(_lag(lagging, time.monotonic() + seconds)) if lagging else None
    try:
        written = await _write(insert, seconds)
        stops = await lag if lag else 0
        for d in drainers:
            await asyncio.wait_for(d.proc.wait(), timeout=TAIL_S + EXIT_S)
    finally:
        if lag and not lag.done():
            lag.cancel()
            await asyncio.gather(lag, return_exceptions=True)
        for d in drainers:
            if d.proc.returncode is None:
                d.proc.kill()
                await d.proc.wait()
    for d in drainers:
        assert d.proc.returncode == 0, f"{d.name}: {d.tail()}"
    out = tmp / "export"
    await _python(
        ["-m", "server.cli", "governance-journal", "export", "--out", str(out)], env, EXPORT_S
    )
    notes = [p.read_bytes() for p in sorted((out / "seq").iterdir())]
    return _Run(started, written, notes, {d.name: d.passes() for d in drainers}, stops)


def _alert_threshold() -> float:
    """The age `LoomGovernanceJournalFailing` fires above, read from its rule."""
    groups = yaml.safe_load(RULES.read_text())["groups"]
    (expr,) = [r["expr"] for g in groups for r in g["rules"] if r.get("alert") == ALERT]
    return float(expr.rsplit(">", 1)[1])


def _slow_passes(run: _Run, waited: Mapping[str, float]) -> str:
    """The passes longer than the worker's interval, and the change that waited longest: a
    pass under the lease keeps the other drainer out for as long as it runs."""
    late = max(run.written, key=waited.__getitem__)
    lines = [f"{late} waited {waited[late]:.1f} s"]
    for name, passes in run.passes.items():
        lines += [
            f"{name} began {p['began']}, took {p['took_s']} s, leased {p['leased']}, "
            f"undrained {p['undrained']}, replica delay {p['replica_delay_s']}, {p['error']}"
            for p in passes
            if p["took_s"] > INTERVAL_S or p["error"]
        ]
    return "\n".join(lines)


def _check(run: _Run, outbox_ids: set[str], capsys: pytest.CaptureFixture[str]) -> None:
    """The journal the run left, and what each drainer read while it ran."""
    threshold = _alert_threshold()
    parsed = [journal_store.parse_note(note.decode()) for note in run.notes]
    assert [p.seq for p in parsed] == list(range(1, len(parsed) + 1))
    for note, p in zip(run.notes, parsed[1:], strict=False):
        assert p.prev == hashlib.sha256(note).digest(), p.seq
    for a, b in itertools.pairwise(parsed):
        assert a.appended_at <= b.appended_at, b.seq
    journalled = Counter(str(p.record["record_id"]) for p in parsed)
    assert [i for i, n in journalled.items() if n > 1] == []
    assert set(run.written) <= outbox_ids  # no row left the outbox
    assert sorted(outbox_ids - journalled.keys()) == []
    waited = {
        str(p.record["record_id"]): (
            p.appended_at - journal_store.parse_time(p.record["committed_at"])
        ).total_seconds()
        for p in parsed
    }
    worst = max(waited[i] for i in run.written)
    readings = [
        line["oldest_undrained_seconds"]
        for lines in run.passes.values()
        for line in lines
        if line["measured"]
    ]
    with capsys.disabled():
        print(
            f"\ngovernance journal load: {len(run.written)} changes, {len(parsed)} records; "
            f"longest wait {worst:.1f} s, highest reading {max(readings, default=0)} s; "
            + ", ".join(
                f"{name} drained {sum(line['leased'] for line in lines)} of {len(lines)} passes"
                for name, lines in run.passes.items()
            )
        )
    assert worst <= threshold, _slow_passes(run, waited)
    assert readings and max(readings) <= threshold  # the alert's expression stays false
    for name, lines in run.passes.items():
        assert any(line["leased"] for line in lines), (name, lines[-5:])
    # The treatments ran: one clock behind, and one replica behind past the write margin.
    skews = [line["skew_s"] for line in run.passes["skewed"] if line["skew_s"] is not None]
    assert skews and statistics.median(skews) <= -SKEW_S / 2, skews[:5]
    if run.stops:
        delays = [d for line in run.passes["behind"] if (d := line["replica_delay_s"]) is not None]
        assert delays and max(delays) > pg.write_margin().total_seconds(), delays[-5:]


def _no_outbox_mutation(shape: ReplicaStack, since: datetime) -> None:
    """Neither replica ran or logged a mutation or lightweight DELETE on the outbox."""
    for i in range(len(shape.ports)):
        client = shape.client(i)
        try:
            client.command("SYSTEM FLUSH LOGS query_log")
            [(mutations,)] = client.query(_MUTATIONS, parameters={"db": shape.database}).result_rows
            [(removals,)] = client.query(
                _REMOVALS,
                parameters={
                    "since": int(since.timestamp()),
                    "table": f"{shape.database}.governance_outbox",
                },
            ).result_rows
        finally:
            client.close()
        assert (int(mutations), int(removals)) == (0, 0), f"ch-{i + 1}"


def _seconds() -> float:
    return float(os.environ["LOOM_GOVERNANCE_JOURNAL_LOAD_S"])


async def test_the_bucket_journal_keeps_up_with_a_skewed_and_a_lagging_drainer(
    two_replica_shape: ReplicaStack, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    endpoint = os.environ.get("LOOM_TEST_S3_ENDPOINT") or pytest.skip("needs LOOM_TEST_S3_ENDPOINT")
    import boto3

    keys = {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test"}
    bucket = f"loom-it-load-{uuid.uuid4().hex[:12]}"
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=keys["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=keys["AWS_SECRET_ACCESS_KEY"],
    )
    s3.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
    env = {
        **two_replica_shape.env,
        **keys,
        "AWS_DEFAULT_REGION": "us-east-1",
        "LOOM_DOCUMENT_OBJECT_STORE": "s3",
        "LOOM_DOCUMENT_S3_BUCKET": bucket,
        "LOOM_DOCUMENT_S3_ENDPOINT_URL": endpoint,
        "LOOM_DOCUMENT_S3_REGION": "us-east-1",
        "LOOM_DOCUMENT_S3_PREFIX": "it/originals",
        "LOOM_GOVERNANCE_JOURNAL_STORE": "bucket",
        "LOOM_GOVERNANCE_JOURNAL_OBJECT_LOCK_DAYS": "1",
    }
    client = two_replica_shape.client(0)
    columns = list(outbox.COLUMNS)

    async def insert(rows: list[dict[str, Any]]) -> None:
        data = [[r[c] for c in columns] for r in rows]
        await asyncio.to_thread(
            client.insert,
            "governance_outbox",
            data,
            column_names=columns,
            database=two_replica_shape.database,
        )

    try:
        run = await _run(two_replica_shape, env, _seconds(), tmp_path, insert)
        rows = client.query(
            f"SELECT toString(record_id) FROM {two_replica_shape.database}.governance_outbox"
        ).result_rows
    finally:
        client.close()
    _check(run, {str(r[0]) for r in rows}, capsys)
    _no_outbox_mutation(two_replica_shape, run.started)


async def test_the_postgres_journal_keeps_up_with_a_skewed_drainer(
    two_replica_shape_pg: ReplicaStack, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncpg

    env = {**two_replica_shape_pg.env, "LOOM_GOVERNANCE_JOURNAL_STORE": "postgres"}
    conn = await asyncpg.connect(env["LOOM_PG_DSN"])

    async def insert(rows: list[dict[str, Any]]) -> None:
        await conn.execute(outbox.INSERT_PG, *[[r[c] for r in rows] for c in outbox.COLUMNS])

    try:
        run = await _run(two_replica_shape_pg, env, _seconds(), tmp_path, insert)
        rows = await conn.fetch("SELECT record_id::text AS id FROM loom.governance_outbox")
    finally:
        await conn.close()
    _check(run, {str(r["id"]) for r in rows}, capsys)
