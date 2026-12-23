"""`loom restore-drill` end to end (`docs/operations/backup-and-recovery.md#the-restore-drill`).
A deployment of its own on the ClickHouse under test, its governance journal on a bucket,
writes a memory and a document and takes `loom backup run` of every group, then erases
the namespace, which the journal holds. `loom restore-drill run` restores the paths into
a second, empty ClickHouse whose `backups` disk is the first's directory, reconciles with
the journal read only, and passes: the erasure is made again, its census finds nothing
left, and the report times each step. `record` then writes the drill's row in the
deployment's `loom.backup_points`.

The second ClickHouse answers on 127.0.0.1 at LOOM_TEST_DRILL_CH_PORT, which with
LOOM_TEST_S3_ENDPOINT the nightly `restore-drill` job sets; without them the test skips."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.core.backup_groups import GROUPS
from tests.integration import _journal as journal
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


@pytest.fixture
def production() -> Iterator[tuple[str, dict[str, str]]]:
    """The deployment's server, its workers on so the drainer fills the journal, and its
    environment, once the journal's coverage starts a reconcile's margin before now: a
    backup taken earlier would replay from before the journal's first record."""
    from server.cli.restore import margin

    env = {
        **journal.bucket_env("drill/originals"),
        "LOOM_BACKGROUND_WORKERS": "on",
        "LOOM_BACKUP_DESTINATION": "disk:backups",
        "LOOM_JWT_KEYRING_REFRESH_SECONDS": "2",
        "LOOM_GOVERNANCE_JOURNAL_FAILURE_DOMAIN": "another zone",
    }
    with loom_server("drill-production", env, ready_timeout=_BOOT_S) as url:
        journal.first_key(env)
        time.sleep(margin().total_seconds() + 5)
        yield url, env


def _post(url: str, bearer: str, op: str, body: dict[str, Any]) -> None:
    with httpx.Client(base_url=url, timeout=120.0) as c:
        r = c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"})
    assert r.status_code == 200, r.text[:300]


def _backup(env: dict[str, str]) -> dict[str, str]:
    """`loom backup run` of every group: each group's path."""
    run = journal.cli(env, "backup", "run", *(f"--group={g}" for g in GROUPS), "--json")
    assert run.returncode == 0, journal.output(run)
    lines = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
    assert [(o["group"], o["status"]) for o in lines] == [(g, "completed") for g in GROUPS]
    return {o["group"]: o["path"] for o in lines}


def _restrictive_since(since: datetime) -> list[str]:
    client = ch_client_from_env()
    try:
        rows = client.query(
            "SELECT toString(record_id) FROM loom.governance_outbox"
            " WHERE effect = 'restrictive' AND committed_at >= {since:DateTime64(6)}",
            parameters={"since": since.replace(tzinfo=None)},
        ).result_rows
    finally:
        client.close()
    return [str(r) for (r,) in rows]


def _drill_rows() -> list[tuple[Any, ...]]:
    client = ch_client_from_env()
    try:
        return [
            tuple(r)
            for r in client.query(
                "SELECT status, JSONExtractString(detail, 'verdict') FROM loom.backup_points"
                " WHERE table_group = 'drill'"
            ).result_rows
        ]
    finally:
        client.close()


def test_a_drill_restores_every_group_makes_the_erasure_again_and_passes(
    production: tuple[str, dict[str, str]], tmp_path: Path
) -> None:
    """Fails when the drill does not restore the paths `loom backup run` printed into an
    empty ClickHouse, when its reconcile does not make again an erasure the journal holds
    or its census finds a row of it, when the report lacks a step's time or does not pass,
    or when `record` writes no passed drill row."""
    url, env = production
    org, namespace = unique_org("drill"), "team"
    admin = token(org, namespace, f"sa:admin-{uuid.uuid4().hex[:6]}", role="admin")
    at = {"org": org, "namespace": namespace}
    _post(url, admin, "memory.set", {**at, "agent": AGENT, "memory_key": "fact/plan", "value": "x"})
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
    paths = _backup(env)

    erased = datetime.now(UTC)
    _post(
        url,
        admin,
        "erasure.request",
        {
            **at,
            "scope_type": "namespace",
            "scope_value": namespace,
            "requester": "admin@example.com",
        },
    )
    records = _restrictive_since(erased)
    assert records, "the erasure wrote no restrictive record"
    journal.wait_held(env, records)

    drill = {
        **env,
        "LOOM_CH_PORT": os.environ["LOOM_TEST_DRILL_CH_PORT"],
        "LOOM_BACKGROUND_WORKERS": "off",
    }
    report_path = tmp_path / "drill.json"
    run = journal.cli(
        drill,
        "restore-drill",
        "run",
        "--capacity-class=10m",
        *(f"--from={group}={path}" for group, path in paths.items()),
        f"--report={report_path}",
    )
    assert run.returncode == 0, journal.output(run)
    report = json.loads(report_path.read_text())
    assert (report["verdict"], report["reasons"], report["errors"]) == ("passed", [], [])
    assert (report["reconcile_exit"], report["census_rows"]) == (0, 0)
    assert report["removals_applied"] >= 1
    assert set(report["points"]) == set(GROUPS)
    timings = report["timings"]
    assert min(timings.values()) >= 0, timings
    assert timings["restore_s"] > 0 and timings["journal_replay_s"] > 0, timings
    assert timings["total_s"] >= timings["restore_s"] + timings["journal_replay_s"], timings

    recorded = journal.cli(env, "restore-drill", "record", f"--report={report_path}")
    assert recorded.returncode == 0, journal.output(recorded)
    assert ("completed", "passed") in _drill_rows()
