"""The documents scale ladder's smoke rung end to end on stacks of its own (`--local`):
every leg under both storage authorities with zero residue, and no container, volume or
network left behind, after a failure injected midway too. Each run starts a ClickHouse, a
Postgres and a server in containers, and the smoke rung takes about an hour, so it runs
only with LOOM_BENCH_STACKS=1, on a host with docker and the free disk the ladder's guard
asks for. As every test under tests/integration, it also needs an explicit LOOM_CH_HOST,
which it never uses: the suite refuses any ClickHouse client without one.

    LOOM_BENCH_STACKS=1 LOOM_CH_HOST=127.0.0.1 PYTHONPATH=$PWD .venv/bin/python -m pytest \
        tests/integration/test_bench_documents_ladder_stack.py
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

import pytest

from bench import documents_scale_ladder as ladder

pytestmark = pytest.mark.bench

CAPS = ["--ch-memory", "3g", "--ch-cpus", "4", "--pg-memory", "1g", "--seconds", "5"]


@pytest.fixture(autouse=True)
def _stacks_on() -> None:
    if os.environ.get("LOOM_BENCH_STACKS") != "1":
        pytest.skip("starts containers of its own: set LOOM_BENCH_STACKS=1 (and LOOM_CH_HOST)")


def _left_behind() -> list[str]:
    """The containers and networks of this process's stacks that still exist, by the exact
    names `LocalStack` gives them."""
    tags = [f"loom-ladder-{a[:2]}-{os.getpid()}" for a in ladder.BOTH]
    names = {f"{t}-{kind}" for t in tags for kind in ("ch", "pg", "pg-net")}

    def listed(*cmd: str) -> set[str]:
        out = subprocess.run(["docker", *cmd], capture_output=True, text=True, check=True)
        return set(out.stdout.split())

    found = listed("ps", "-a", "--format", "{{.Names}}") | listed(
        "network", "ls", "--format", "{{.Name}}"
    )
    return sorted(names & found)


def test_a_smoke_ladder_runs_every_leg_of_both_authorities(tmp_path: Any) -> None:
    out = tmp_path / "smoke.json"
    argv = ["--rung", "smoke", "--local", *CAPS, "--server-log-dir", str(tmp_path)]
    code = ladder.main([*argv, "--out", str(out)])
    result = json.loads(out.read_text())
    assert code == 0, [c for c in result["verdicts"] if c["verdict"] == "fail"]
    rows = result["rows"]
    for authority in ladder.BOTH:
        for leg in ladder.LEGS:
            assert any(r["leg"] == leg and r["authority"] == authority for r in rows), leg
    deletion = {r["authority"]: r for r in rows if r["leg"] == "org-deletion"}
    assert deletion["clickhouse"]["status"] == "completed"
    assert not any(deletion["clickhouse"]["residue"].values())
    assert deletion["postgres"]["not_run"] == ladder.NOT_RUN
    # two points: every figure is reported as not fit
    assert all(f["status"].startswith("not fit") for fs in result["fits"].values() for f in fs)
    assert _left_behind() == []


def test_a_failure_midway_leaves_no_container(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(lad: ladder.Ladder, point: ladder.Point) -> dict[str, Any]:
        raise RuntimeError("injected midway")

    monkeypatch.setattr(ladder, "ingest_leg", fail)
    argv = ["--rung", "smoke", "--local", "--authority", "postgres", "--leg", "ingest", *CAPS]
    with pytest.raises(RuntimeError, match="injected midway"):
        ladder.main([*argv, "--server-log-dir", str(tmp_path), "--out", str(tmp_path / "x.json")])
    assert _left_behind() == []
