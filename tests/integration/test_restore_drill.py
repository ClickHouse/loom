"""`loom restore-drill` end to end (`docs/operations/backup-and-recovery.md#the-restore-drill`),
under each storage authority. A deployment of its own on the ClickHouse under test writes a
memory and a document, takes `loom backup run` of every group, then erases the namespace,
which the governance journal holds. `loom restore-drill run` restores the paths into a
second, empty ClickHouse whose `backups` disk is the first's directory, with stores of its
own as the docs ask, reconciles with a copy of the journal read only, and passes with each
step timed. `record` then writes the drill's row in the deployment's `loom.backup_points`.

Under the ClickHouse authority the journal is on the deployment's document bucket of a
local S3-compatible store (`LOOM_TEST_S3_ENDPOINT`), and the drill's own bucket holds a
copy of the journal alone: the reconcile makes the erasure again and its census finds
nothing left. Under the Postgres authority (`LOOM_PG_DSN`) the journal is in Postgres, and
the drill's Postgres is a copy of the deployment's taken once its server stops. A second
namespace's documents are searched there through an `hnsw` index: the reconcile resets
every document index, and the drill builds it again and loads its graphs.

The second ClickHouse answers on 127.0.0.1 at LOOM_TEST_DRILL_CH_PORT, which the nightly
`restore-drill` job sets; without it the test skips."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.core.backup_groups import GROUPS
from tests.integration import _journal as journal
from tests.integration._eventually import wait_until
from tests.integration._pg_database import copy_database, create_database, drop_database
from tests.integration._required_receipts import AGENT, token
from tests.integration._resources import ch_client_from_env, unique_org
from tests.integration._spawn import loom_server

pytestmark = [
    pytest.mark.recovery,
    pytest.mark.destructive,
    pytest.mark.lite_differs("restores native backups into a second ClickHouse"),
    pytest.mark.skipif(
        not os.environ.get("LOOM_TEST_DRILL_CH_PORT"),
        reason="needs a second, empty ClickHouse sharing the backups disk "
        "(LOOM_TEST_DRILL_CH_PORT)",
    ),
]

_BOOT_S = 900.0
# How long the leases a copy of the deployment's Postgres carries may stay live.
_QUIET_S = 300.0
_CHUNKED_S = 180.0
# The drill's rebuild waits the build worker's interval after each pass, as the workers
# do: two migrates, the restore, the reconcile and several build passes, inside the job's
# hour.
_DRILL_S = 1800.0
TEAM, LIBRARY = "team", "library"
# The library's forty documents: each subject's five are nearest to each other by far.
SUBJECTS = ("otters", "herons", "badgers", "lynxes", "marmots", "ibises", "tapirs", "gannets")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")


@dataclass(frozen=True)
class Production:
    authority: str
    url: str
    env: dict[str, str]
    server: subprocess.Popen[bytes]
    cleanup: ExitStack
    # Under the Postgres authority: the server's admin DSN and the deployment's database.
    admin: str = ""
    pg_name: str = ""

    @property
    def database(self) -> str:
        return self.env["LOOM_CH_DATABASE"]

    def drill_env(self) -> dict[str, str]:
        """The drill deployment's environment: the deployment's on the second ClickHouse,
        with no worker and stores of its own, a document bucket holding a copy of the
        journal alone, or a copy of the deployment's Postgres once its server stopped and
        the leases and heartbeats the copy carries ended."""
        from server.core.instances import live_window_s
        from server.core.leases import ROW_LIVE_COUNT

        drill = {
            **self.env,
            "LOOM_CH_PORT": os.environ["LOOM_TEST_DRILL_CH_PORT"],
            "LOOM_BACKGROUND_WORKERS": "off",
        }
        if self.authority == "clickhouse":
            return drill | journal.bucket_copy(self.env)
        self.server.terminate()
        self.server.wait(timeout=60)
        stopped = time.monotonic()
        name, dsn = asyncio.run(copy_database(self.admin, self.pg_name))
        self.cleanup.callback(lambda: asyncio.run(drop_database(self.admin, name)))
        wait_until(
            lambda: journal.pg_rows({"LOOM_PG_DSN": dsn}, ROW_LIVE_COUNT, "") == [(0,)],
            max_wait=_QUIET_S,
            interval=2,
            description="the copy's leases to end",
        )
        time.sleep(max(0.0, stopped + live_window_s() + 1 - time.monotonic()))
        return drill | {"LOOM_PG_DSN": dsn}


@pytest.fixture
def production(request: pytest.FixtureRequest) -> Iterator[Production]:
    """A deployment of its own under the authority the case names (`request.param`), in
    databases of its own, its workers on so the drainer fills the journal, once the
    journal's coverage starts a reconcile's margin before now: a backup taken earlier
    would replay from before the journal's first record."""
    from server.cli.restore import margin

    authority = request.param
    database = f"loom_drill_{authority}"
    env = {
        "LOOM_STORAGE_AUTHORITY": authority,
        "LOOM_CH_DATABASE": database,
        "LOOM_CH_TELEMETRY_DATABASE": f"{database}_telemetry",
        "LOOM_BACKGROUND_WORKERS": "on",
        "LOOM_BACKUP_DESTINATION": "disk:backups",
        "LOOM_JWT_KEYRING_REFRESH_SECONDS": "2",
        "LOOM_GOVERNANCE_JOURNAL_FAILURE_DOMAIN": "another zone",
        # The library's forty chunks may take an index.
        "LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS": "1",
    }
    processes: list[subprocess.Popen[bytes]] = []
    with ExitStack() as cleanup:
        admin = name = ""
        if authority == "postgres":
            admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
            name, env["LOOM_PG_DSN"] = asyncio.run(create_database(admin))
            cleanup.callback(lambda: asyncio.run(drop_database(admin, name)))
        else:
            env |= journal.bucket_env("drill/originals")
        url = cleanup.enter_context(
            loom_server(f"drill-{authority}", env, ready_timeout=_BOOT_S, processes=processes)
        )
        journal.first_key(env)
        time.sleep(margin().total_seconds() + 5)
        yield Production(authority, url, env, processes[0], cleanup, admin, name)


def _post(url: str, bearer: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=url, timeout=120.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"})


def _ok(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 200, r.text[:300]
    return dict(r.json())


def _library(url: str, org: str) -> None:
    """The library's documents, searched through an `hnsw` index once each is chunked."""
    librarian = token(org, LIBRARY, f"sa:librarian-{uuid.uuid4().hex[:6]}", role="admin")
    at = {"org": org, "namespace": LIBRARY}
    entries = [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": f"{s} {s} {s} at the {p}"}
        for s in SUBJECTS
        for p in PLACES
    ]
    _ok(_post(url, librarian, "knowledge.bulk_add", {**at, "entries": entries}))

    def chunked() -> bool:
        r = _post(url, librarian, "knowledge.vector_search_status", at)
        return r.status_code == 200 and r.json()["chunks_live"] == len(entries)

    wait_until(chunked, max_wait=_CHUNKED_S, interval=3, description="the library chunked")
    switched = _ok(_post(url, librarian, "knowledge.vector_search_set", {**at, "method": "hnsw"}))
    assert switched["method"] == "hnsw", switched


def _backup(env: dict[str, str]) -> dict[str, str]:
    """`loom backup run` of every group: each group's path."""
    run = journal.cli(env, "backup", "run", *(f"--group={g}" for g in GROUPS), "--json")
    assert run.returncode == 0, journal.output(run)
    lines = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
    assert [(o["group"], o["status"]) for o in lines] == [(g, "completed") for g in GROUPS]
    return {o["group"]: o["path"] for o in lines}


def _restrictive_since(production: Production, since: datetime) -> list[str]:
    """The restrictive outbox rows committed since `since`, read where the server wrote
    them: Postgres under its authority, else ClickHouse."""
    if production.authority == "postgres":
        rows = journal.pg_rows(
            production.env,
            "SELECT record_id::text FROM loom.governance_outbox"
            " WHERE effect = 'restrictive' AND committed_at >= $1",
            since,
        )
        return [str(r) for (r,) in rows]
    client = ch_client_from_env()
    try:
        found = client.query(
            f"SELECT toString(record_id) FROM {production.database}.governance_outbox"
            " WHERE effect = 'restrictive' AND committed_at >= {since:DateTime64(6)}",
            parameters={"since": since.replace(tzinfo=None)},
        ).result_rows
    finally:
        client.close()
    return [str(r) for (r,) in found]


def _drill_rows(database: str) -> list[tuple[Any, ...]]:
    client = ch_client_from_env()
    try:
        return [
            tuple(r)
            for r in client.query(
                f"SELECT status, JSONExtractString(detail, 'verdict') FROM {database}.backup_points"
                " WHERE table_group = 'drill'"
            ).result_rows
        ]
    finally:
        client.close()


def _drill_passes(production: Production, org: str, tmp_path: Path) -> dict[str, Any]:
    """A memory and a document written in `org`'s team namespace, every group backed up,
    the namespace erased, and the drill run from the paths into the second ClickHouse: its
    report, once it passed with each step timed, its reconcile read the erasure's records
    from the journal's copy and made them again, and `record` wrote a passed drill row."""
    url, env = production.url, production.env
    admin = token(org, TEAM, f"sa:admin-{uuid.uuid4().hex[:6]}", role="admin")
    at = {"org": org, "namespace": TEAM}
    _ok(
        _post(
            url,
            admin,
            "memory.set",
            {**at, "agent": AGENT, "memory_key": "fact/plan", "value": "x"},
        )
    )
    _ok(
        _post(
            url,
            admin,
            "knowledge.add",
            {
                **at,
                "source_uri": f"https://docs.example.com/drill/{uuid.uuid4().hex[:8]}",
                "title": "Release notes",
                "content": "The release drains each replica before its restart.",
            },
        )
    )
    paths = _backup(env)

    erased = datetime.now(UTC)
    _ok(
        _post(
            url,
            admin,
            "erasure.request",
            {
                **at,
                "scope_type": "namespace",
                "scope_value": TEAM,
                "requester": "admin@example.com",
            },
        )
    )
    records = _restrictive_since(production, erased)
    assert records, "the erasure wrote no restrictive record"
    journal.wait_held(env, records)

    report_path = tmp_path / "drill.json"
    run = journal.cli(
        production.drill_env(),
        "restore-drill",
        "run",
        "--capacity-class=10m",
        *(f"--from={group}={path}" for group, path in paths.items()),
        f"--report={report_path}",
        timeout=_DRILL_S,
    )
    assert run.returncode == 0, journal.output(run)
    report: dict[str, Any] = json.loads(report_path.read_text())
    assert (report["verdict"], report["reasons"], report["errors"]) == ("passed", [], [])
    assert (report["reconcile_exit"], report["census_rows"]) == (0, 0)
    assert set(report["points"]) == set(GROUPS)
    timings = report["timings"]
    assert min(timings.values()) >= 0, timings
    assert timings["restore_s"] > 0 and timings["journal_replay_s"] > 0, timings
    steps = timings["restore_s"] + timings["journal_replay_s"] + timings["index_rebuild_s"]
    assert timings["total_s"] >= steps, timings
    # The erasure's records, read from the journal's copy: made again from the record, or,
    # under the Postgres authority, from the erasure ledger the Postgres copy holds.
    reconciled = json.loads(report_path.with_name("drill.json.reconcile.json").read_text())
    statuses = {r["record_id"]: r["status"] for r in reconciled["restrictive"]}
    assert {statuses.get(r) for r in records} <= {"applied", "skipped"}, statuses

    recorded = journal.cli(env, "restore-drill", "record", f"--report={report_path}")
    assert recorded.returncode == 0, journal.output(recorded)
    assert ("completed", "passed") in _drill_rows(production.database)
    return report


@pytest.mark.parametrize("production", ["clickhouse"], indirect=True)
def test_a_drill_from_a_copy_of_a_bucket_journal_makes_the_erasure_again_and_passes(
    production: Production, tmp_path: Path
) -> None:
    """Fails when the drill does not restore the paths `loom backup run` printed into an
    empty ClickHouse with a bucket of its own, when its reconcile does not read the erasure
    from the copy of the journal that bucket holds or does not apply it again, or its census
    finds a row of it, when the report lacks a step's time or does not pass, or when
    `record` writes no passed drill row."""
    report = _drill_passes(production, unique_org("drill"), tmp_path)
    assert report["removals_applied"] >= 1, report


@pytest.mark.parametrize("production", ["postgres"], indirect=True)
def test_a_drill_beside_a_copy_of_postgres_builds_the_reset_index_again_and_passes(
    production: Production, tmp_path: Path
) -> None:
    """Fails when the drill does not restore the paths `loom backup run` printed into an
    empty ClickHouse beside a copy of the deployment's Postgres, when its reconcile does not
    make the erasure again, when the `hnsw` index the reconcile reset is not built again
    and loaded within the drill's time, when an index is left not ready, when the report
    lacks a step's time or does not pass, or when `record` writes no passed drill row."""
    org = unique_org("drill")
    _library(production.url, org)
    report = _drill_passes(production, org, tmp_path)
    rebuilt = report["index_rebuild"]["documents"]
    assert report["index_resets"] >= 1 and rebuilt["reset"] >= 1, report
    assert (rebuilt["rebuilt"], rebuilt["failed"], rebuilt["not_taken"]) == (
        rebuilt["reset"],
        0,
        0,
    ), report
    assert report["timings"]["index_rebuild_s"] > 0, report
    assert f"documents:{org}/{LIBRARY}" in report["scopes_warm_s"], report
    assert report["scopes_not_ready"] == {}, report
