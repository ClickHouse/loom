"""The tenant-isolation check: both isolation files, whole, in every mode, with auth on.

`tests/integration/test_cross_principal_leakage.py` and `test_read_scope_isolation.py`
are the registry-driven checks of tenant isolation (AGENTS.md). ci.yml's
`tenant-isolation` job runs them, and nothing else, once per server mode (ClickHouse,
Postgres 16 and 18), and `tenant-isolation-lite` once on Loom Lite's embedded chDB. This
census reads ci.yml and the two files and fails when:

- a mode has no check, a check runs with auth off, or a Postgres check runs under
  another storage authority;
- a check's command names another file, narrows one (`-k`, `-m`, `--deselect`, `::`) or,
  on Lite, leaves out `--auth`;
- another job or step runs either file, or the numbered integration parts do not leave
  them out;
- an isolation file composes a store write of its own (`.command(`, or `INSERT INTO`,
  `ALTER TABLE`, `DELETE FROM` or `TRUNCATE` in its text): a new version of a row is
  written through Loom's store, which writes it where the mode decides it (a revision
  over the Postgres head under the Postgres authority), never derived from a
  ClickHouse copy;
- an isolation file excuses an op from a walk (`_UNBUILDABLE`), or runs an event loop
  of its own (`asyncio.run`) instead of `tests/integration/_in_process.py`, which
  closes the Postgres pool a store call opens.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
FILES = (
    "tests/integration/test_cross_principal_leakage.py",
    "tests/integration/test_read_scope_isolation.py",
)
SERVERS, LITE = "tenant-isolation", "tenant-isolation-lite"
# Each server mode, with the Postgres major it runs.
SERVER_MODES = {"clickhouse": None, "postgres-16": "16", "postgres-18": "18"}
_HARNESS = "python -m tests.integration._lite_server"
_NARROWED = re.compile(r"(^|\s)(-k|-m|--deselect)(\s|=|$)|::")
_WRITE = re.compile(r"\b(INSERT\s+INTO|ALTER\s+TABLE|DELETE\s+FROM|TRUNCATE)\b", re.IGNORECASE)


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    return jobs


def _runs(job: dict[str, Any]) -> list[tuple[str, str]]:
    return [(step.get("name", ""), step.get("run", "")) for step in job.get("steps", [])]


def _commands(job: dict[str, Any]) -> list[str]:
    return [run for _, run in _runs(job) if "tests/integration/" in run]


def test_every_mode_is_a_check_with_auth_on() -> None:
    jobs = _jobs()
    servers = jobs[SERVERS]
    cells = {
        cell["mode"]: cell.get("postgres") for cell in servers["strategy"]["matrix"]["include"]
    }
    assert cells == SERVER_MODES
    assert servers["name"] == "tenant isolation (${{ matrix.mode }})"
    assert servers["env"]["LOOM_AUTH_REQUIRED"] == "true"
    assert "LOOM_AUTH_REQUIRED" not in str(servers["steps"])
    (postgres,) = [step for step in servers["steps"] if step.get("if") == "matrix.postgres"]
    assert "LOOM_STORAGE_AUTHORITY=postgres" in postgres["run"]
    assert jobs[LITE]["name"] == "tenant isolation (chdb)"


def test_each_check_runs_both_files_whole_and_nothing_else() -> None:
    jobs = _jobs()
    (servers,) = _commands(jobs[SERVERS])
    (lite,) = _commands(jobs[LITE])
    assert servers.startswith("pytest "), servers
    assert lite.startswith(f"{_HARNESS} "), lite
    assert "--auth" in lite.split(), lite
    for command in (servers, lite.removeprefix(_HARNESS)):
        assert sorted(re.findall(r"tests/integration/\S+", command)) == sorted(FILES), command
        assert not _NARROWED.search(command), command


def test_no_other_job_runs_the_isolation_files() -> None:
    for name, job in _jobs().items():
        if name in (SERVERS, LITE):
            continue
        for step, run in _runs(job):
            for word in run.split():
                for path in FILES:
                    if path in word:
                        assert word == f"--ignore={path}", (name, step, word)


def test_the_numbered_parts_leave_the_files_out() -> None:
    (run,) = [
        run
        for step, run in _runs(_jobs()["integration"])
        if step == "pytest (this part of tests/integration)"
    ]
    for path in FILES:
        assert f"--ignore={path}" in run.split(), path


def violations(source: str) -> list[str]:
    """What an isolation file holds that this census refuses, by line."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name) and node.id == "_UNBUILDABLE":
            found.append(f"{node.lineno}: an excused op list")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _WRITE.search(node.value):
                found.append(f"{node.lineno}: a store write in its text")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func, owner = node.func, node.func.value
            if func.attr == "command":
                found.append(f"{node.lineno}: a store command")
            if func.attr == "run" and isinstance(owner, ast.Name) and owner.id == "asyncio":
                found.append(f"{node.lineno}: asyncio.run")
    return sorted(set(found))


def test_the_isolation_files_write_no_store_and_run_no_loop_of_their_own() -> None:
    found = {path: violations((ROOT / path).read_text()) for path in FILES}
    assert found == {path: [] for path in FILES}, found


def test_each_refused_shape_is_found() -> None:
    source = """
_UNBUILDABLE = {"memory.apply": "nested"}
ch.command("SELECT 1")
SQL = "insert into loom.memory SELECT * FROM loom.memory FINAL"
asyncio.run(main())
"""
    assert violations(source) == [
        "2: an excused op list",
        "3: a store command",
        "4: a store write in its text",
        "5: asyncio.run",
    ]
    assert violations('ch.query("SELECT 1")\n_in_process.run(read)\n') == []
