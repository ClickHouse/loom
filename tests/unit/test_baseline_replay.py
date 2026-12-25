"""The parity harness: `bench/baseline_replay.py` runs the SDK package's replay with no
ClickHouse and no server import (the judged phase, imported only when asked, aside), writes
what `loom.parity.replay.run` writes, and the bench gates read the replay's thresholds from
the SDK."""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import loom.parity.thresholds
import pytest
from loom.parity import replay

from bench import _gate, baseline_replay
from tests.unit.parity_fake import FIXTURES, TOKENS, ParityServer

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://loom.example.test"


def argv(out: Path) -> list[str]:
    return [
        "--recording",
        str(FIXTURES / "recording.jsonl"),
        "--map",
        str(FIXTURES / "idmap.csv"),
        "--principal-token",
        "bot=env:BOT_TOKEN",
        "--principal-token",
        "person=env:PERSON_TOKEN",
        "--principal-token",
        "reference=env:REF_TOKEN",
        "--k",
        "3",
        "--out",
        str(out),
    ]


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch) -> ParityServer:
    for name in [n for n in os.environ if n.startswith("LOOM_CH_")]:
        monkeypatch.delenv(name)
    for var, token in TOKENS.items():
        monkeypatch.setenv(var, token)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    return ParityServer().install(monkeypatch)


def test_the_harness_writes_what_the_package_writes(
    srv: ParityServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_BASE_URL", BASE)
    assert baseline_replay.main(argv(tmp_path / "harness")) == 1
    ap = argparse.ArgumentParser()
    replay.add_arguments(ap)
    args = ap.parse_args(argv(tmp_path / "package"))
    assert asyncio.run(replay.run(args, base_url=BASE, default_token=None)) == 1
    for name in ("parity-report.json", "parity-report.md"):
        harness = (tmp_path / "harness" / name).read_bytes()
        assert harness == (tmp_path / "package" / name).read_bytes()
    assert (tmp_path / "harness" / "parity-report.json").read_text() == (
        FIXTURES / "expected_report.json"
    ).read_text()


def test_the_harness_needs_a_server(
    srv: ParityServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    with pytest.raises(SystemExit) as e:
        baseline_replay.main(argv(tmp_path))
    assert e.value.code == 2
    assert srv.requests == []


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
    return names


def test_neither_the_harness_nor_the_package_imports_the_server_or_clickhouse() -> None:
    harness = ROOT / "bench" / "baseline_replay.py"
    for path in [harness, *sorted((ROOT / "sdk/python/loom/parity").glob("*.py"))]:
        tops = {name.split(".")[0] for name in _imports(path)}
        assert not tops & {"server", "clickhouse_connect"}, path
        assert path == harness or "bench" not in tops, path
    # The gate flags, and the judged phase, which the harness imports only when asked.
    bench = {name for name in _imports(harness) if name.split(".")[0] == "bench"}
    assert bench == {"bench"}
    tree = ast.parse(harness.read_text())
    top = {a.name for n in tree.body if isinstance(n, ast.ImportFrom) for a in n.names}
    assert "baseline_judged" not in top


def test_the_harness_loads_no_server_module_without_the_judged_phase() -> None:
    probe = (
        "import json, sys; sys.path[:0] = ['.', 'sdk/python']; from bench import baseline_replay; "
        "print(json.dumps(sorted({m.split('.')[0] for m in sys.modules})))"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True
    )
    loaded = set(json.loads(out.stdout))
    assert not loaded & {"server", "openai", "anthropic", "clickhouse_connect"}


def test_the_bench_gates_read_the_replays_thresholds_from_the_sdk() -> None:
    assert _gate.parity_thresholds() is loom.parity.thresholds
