"""`loom memory import` end to end, run as a subprocess against the server under test: an
import killed mid-run and continued with `--resume` stores each row once with its tags,
sensitivity, valid_at, valid_to and source trace, a dry run writes nothing, and rows land
only in the namespace `--namespace` names."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("mimportcli")
AGENT = "importer"
# Twelve batches; the import is killed once the checkpoint records the third.
ROWS = 2_400
KILL_AFTER = 3
_VECTORS = json.loads((ROOT / "sdk/testdata/secret_vectors.json").read_text(encoding="utf-8"))


def _key(text: str) -> str:
    return "import:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _ns() -> str:
    return f"impcli-{uuid.uuid4().hex[:6]}"


def _value(i: int) -> str:
    """Ten words of letters drawn from row `i`'s digest. Rows share few character
    trigrams, so the test embedder finds no two of them close and the conflict check
    rewrites no peer."""
    digest = b"".join(hashlib.sha256(f"row {i} part {j}".encode()).digest() for j in range(2))
    letters = "".join(chr(ord("a") + b % 26) for b in digest)
    return " ".join(letters[j : j + 6] for j in range(0, 60, 6))


def _rows(n: int) -> list[dict[str, Any]]:
    return [
        {
            "value": _value(i),
            "tags": ["notes", f"topic-{i % 7}"],
            "sensitivity": ("low", "medium")[i % 2],
            "valid_at": f"2025-{i % 12 + 1:02d}-{i % 28 + 1:02d}T08:00:00Z",
            "source_trace": f"notes:{i}",
        }
        for i in range(n)
    ]


def _column(at: str | None) -> str | None:
    """An ISO 8601 UTC time as `toString(t, 'UTC')` prints it."""
    return None if at is None else at.replace("T", " ").removesuffix("Z")


def _write(path: Path, rows: Iterable[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _argv(path: Path, namespace: str, *args: str) -> list[str]:
    head = [sys.executable, "-m", "loom", "memory", "import", "--org", ORG]
    return [*head, "--namespace", namespace, "--agent", AGENT, "--file", str(path), *args]


def _env(base_url: str, token: str, home: Path) -> dict[str, str]:
    """The command's environment: the SDK from this checkout, the server under test, the
    token, and an empty home so no stored session is read."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": str(ROOT / "sdk" / "python"),
        "LOOM_BASE_URL": base_url,
        "LOOM_API_KEY": token,
    }


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=600, check=False)


def _count(ch_client: Any, table: str, namespace: str) -> int:
    where = " AND event_type LIKE 'memory.%'" if table == "audit_log" else ""
    rows = ch_client.query(
        f"SELECT count() FROM loom.{table} WHERE org = {{o:String}} AND namespace = {{n:String}}"
        + where,
        parameters={"o": ORG, "n": namespace},
    ).result_rows
    return int(rows[0][0])


def test_a_killed_import_resumes_and_stores_each_row_once(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any, tmp_path: Path
) -> None:
    ns = _ns()
    # Each third row ends a year from now, so the import sends the first batch as a dry run
    # before any write, and no row has ended by the time it is read back.
    later = datetime.now(UTC).replace(microsecond=0) + timedelta(days=365)
    end = {"valid_to": later.strftime("%Y-%m-%dT%H:%M:%SZ")}
    rows = [{**row, **end} if i % 3 == 0 else row for i, row in enumerate(_rows(ROWS))]
    path = _write(tmp_path / "store.jsonl", rows)
    checkpoint = Path(f"{path}.loom-import.json")
    env = _env(control_plane_url, mint_test_token(org=ORG, namespaces=[ns]), tmp_path)
    proc = subprocess.Popen(
        _argv(path, ns), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    deadline = time.monotonic() + 300
    while proc.poll() is None and time.monotonic() < deadline:
        if checkpoint.exists() and json.loads(checkpoint.read_text())["next_batch"] >= KILL_AFTER:
            break
        time.sleep(0.02)
    assert proc.poll() is None, "the import ended before it could be killed"
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)
    assert json.loads(checkpoint.read_text())["complete"] is False

    done = _run(_argv(path, ns, "--resume", "--json"), env)
    assert done.returncode == 0, done.stderr
    doc = json.loads(done.stdout)
    assert doc["complete"] is True and doc["rows"] == ROWS and doc["batches"] == 12
    totals = doc["totals"]
    assert (totals["refused"], totals["held"], totals["written"] + totals["skipped"]) == (
        0,
        0,
        ROWS,
    )

    keys = ch_client.query(
        "SELECT count(), uniqExact(memory_key) FROM loom.memory "
        "WHERE org = {o:String} AND namespace = {n:String} AND agent = {a:String}",
        parameters={"o": ORG, "n": ns, "a": AGENT},
    ).result_rows
    assert tuple(keys[0]) == (ROWS, ROWS)
    sample = {_key(r["value"]): r for r in rows[:: ROWS // 24]}
    stored = ch_client.query(
        "SELECT memory_key, tags, sensitivity, toString(valid_at, 'UTC'), "
        "toString(valid_to, 'UTC'), source_trace, source_class FROM loom.memory FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND memory_key IN {k:Array(String)}",
        parameters={"o": ORG, "n": ns, "k": list(sample)},
    ).result_rows
    assert len(stored) == len(sample)
    for key, tags, sensitivity, valid_at, valid_to, trace, source_class in stored:
        row = sample[key]
        # The server adds its own labels after the row's tags, such as `sensitivity:medium`.
        assert list(tags[: len(row["tags"])]) == row["tags"]
        assert sensitivity == row["sensitivity"]
        assert (valid_at, valid_to) == (_column(row["valid_at"]), _column(row.get("valid_to")))
        assert (trace, source_class) == (row["source_trace"], "imported")


def test_the_dry_run_writes_nothing(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any, tmp_path: Path
) -> None:
    ns = _ns()
    secret = next(
        "".join(case["parts"]) for case in _VECTORS["cases"] if case["id"] == "credentialed_url_db"
    )
    rows = _rows(250)
    rows[5]["value"] = secret
    path = _write(tmp_path / "store.jsonl", [*rows, rows[0], rows[1]])
    env = _env(control_plane_url, mint_test_token(org=ORG, namespaces=[ns]), tmp_path)
    done = _run(_argv(path, ns, "--dry-run", "--json"), env)
    assert done.returncode == 0, done.stderr
    doc = json.loads(done.stdout)
    assert (doc["dry_run"], doc["rows"], doc["duplicates"], doc["secret_lines"]) == (
        True,
        252,
        2,
        [6],
    )
    assert doc["totals"]["written"] == 249 and doc["checkpoint"] is None
    assert secret not in done.stdout + done.stderr
    assert not Path(f"{path}.loom-import.json").exists()
    for table in ("memory", "memory_embeddings", "audit_log"):
        assert _count(ch_client, table, ns) == 0, table


@pytest.mark.parametrize(
    "grant", [{"namespaces": ["elsewhere"]}, {"roles": ["viewer"]}], ids=["other", "viewer"]
)
def test_a_token_without_writer_on_the_namespace_stores_nothing(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    tmp_path: Path,
    grant: dict[str, list[str]],
) -> None:
    ns = _ns()
    path = _write(tmp_path / "store.jsonl", _rows(3))
    token = mint_test_token(org=ORG, **{"namespaces": [ns], **grant})
    done = _run(_argv(path, ns), _env(control_plane_url, token, tmp_path))
    assert done.returncode == 1, done.stderr
    assert "continue with: " in done.stderr
    assert _count(ch_client, "memory", ns) == 0


def test_rows_land_only_in_the_named_namespace(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any, tmp_path: Path
) -> None:
    ns, other = _ns(), _ns()
    path = _write(tmp_path / "store.jsonl", _rows(3))
    token = mint_test_token(org=ORG, namespaces=[ns, other])
    done = _run(_argv(path, ns), _env(control_plane_url, token, tmp_path))
    assert done.returncode == 0, done.stderr
    assert (_count(ch_client, "memory", ns), _count(ch_client, "memory", other)) == (3, 0)
