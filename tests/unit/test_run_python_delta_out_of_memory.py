"""run_python_delta.sh when scip-python runs out of memory: node prints its own message
above a native stack trace longer than the tier's record keeps, so the harness ends its
output with a fixed line that names the heap. The record's error line is that line, and
its fix, in the record and in the problems banner alike, names the heap setting and the
sandbox's data limit. Any other failure of the indexer keeps the indexer's own fix."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from server.code.app.index import compiler_tier
from server.code.app.index import tier_health as health_app
from server.code.app.index.output_mask import Unmasked
from server.code.domain.index import tier_health

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_python_delta.sh"


def _frames(n: int) -> str:
    """A native stack trace of `n` frames, as node prints below a fatal error."""
    return f"""echo "----- Native stack trace -----" >&2
for i in $(seq 1 {n}); do
  echo " $i: 0x13dfd98 v8::internal::HeapAllocator::AllocateRawWithRetryOrFailSlowPath(int, v8::internal::AllocationType) [node]" >&2
done
"""


# What node 22 prints when V8 reaches --max-old-space-size: its message, then a native stack
# trace of about 1.6 kB.
_V8_OUT_OF_HEAP = f"""echo "<--- JS stacktrace --->" >&2
echo "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory" >&2
{_frames(15)}exit 134
"""
# What node prints when the kernel refuses an allocation outside the JS heap (a zone, the
# parser, code space) at the data limit, with about 4 kB of frames.
_PROCESS_OUT_OF_MEMORY = f"""echo "FATAL ERROR: Zone Allocation failed - process out of memory" >&2
{_frames(36)}exit 134
"""
# What node prints when the kernel refuses its memory below the heap limit.
_BAD_ALLOC = """echo "terminate called after throwing an instance of 'std::bad_alloc'" >&2
echo "  what():  std::bad_alloc" >&2
exit 134
"""
# V8's trap on an allocation the kernel refused (SIGTRAP).
_V8_CHECK_FAILED = f"""echo "#" >&2
echo "# Fatal error in , line 0" >&2
echo "# Check failed: (result.ptr) != nullptr." >&2
echo "#" >&2
{_frames(15)}exit 133
"""
_OTHER_FAILURE = """echo "Error: Cannot read properties of undefined (reading 'kind')" >&2
exit 1
"""


def _harness(tmp_path: Path, indexer: str) -> subprocess.CompletedProcess[str]:
    """The harness in the worker's mode over a one-file tree, its first run, with a stub
    scip-python that records its NODE_OPTIONS and then runs `indexer`."""
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.py").write_text("x = 1\n")
    git = ["git", "-C", str(tree)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "a.py"], check=True)
    subprocess.run(
        [*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a"], check=True
    )
    head = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    scip = tmp_path / "scip-python"
    scip.write_text(
        f'#!/usr/bin/env bash\necho "$NODE_OPTIONS" >"{tmp_path}/node_options"\n{indexer}'
    )
    scip.chmod(0o755)
    env = {
        **os.environ,
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": sys.executable,
        "SCIP_PYTHON": str(scip),
        "SCIP_PYTHON_HEAP_MB": "6144",
    }
    return subprocess.run(
        ["bash", str(_SCRIPT), str(tree), "--full", head], env=env, capture_output=True, text=True
    )


def _record(done: subprocess.CompletedProcess[str]) -> tier_health.TierHealth:
    """The record the worker writes for this harness exit (the job merges its streams)."""
    out = done.stdout + done.stderr
    err = compiler_tier.harness_failure(done.returncode, out, Unmasked(out.encode()))
    return tier_health.failed(None, "python", health_app.error_text(err), _T0, kind=err.kind)


@pytest.mark.parametrize(
    ("indexer", "code"),
    [
        (_V8_OUT_OF_HEAP, 134),
        (_PROCESS_OUT_OF_MEMORY, 134),
        (_BAD_ALLOC, 134),
        (_V8_CHECK_FAILED, 133),
    ],
    ids=["heap", "process", "bad_alloc", "check_failed"],
)
def test_an_indexer_out_of_memory_ends_on_a_line_that_names_the_heap(
    tmp_path: Path, indexer: str, code: int
) -> None:
    done = _harness(tmp_path, indexer)
    assert done.returncode == code
    assert (tmp_path / "node_options").read_text().strip() == "--max-old-space-size=6144"
    assert done.stderr.splitlines()[-1] == ">> scip-python ran out of memory: heap 6144 MiB"
    assert not (tmp_path / "delta.json").exists()
    rec = _record(done)
    assert rec.kind == "harness"
    assert tier_health.error_line(rec.kind, rec.error) == (
        ">> scip-python ran out of memory: heap 6144 MiB"
    )
    assert "LOOM_CODE_SCIP_PY_HEAP_MB" in rec.fix and "LOOM_CODE_SANDBOX_MEMORY_MB" in rec.fix
    # the banner reads the kept record, which still holds the line
    assert tier_health.fix_for(rec.kind, rec.error, name_where=False) == rec.fix


def test_any_other_indexer_failure_keeps_the_indexers_fix(tmp_path: Path) -> None:
    done = _harness(tmp_path, _OTHER_FAILURE)
    assert done.returncode == 1
    assert "ran out of memory" not in done.stderr
    rec = _record(done)
    assert rec.kind == "harness" and "LOOM_CODE_SCIP_PY_HEAP_MB" not in rec.fix
    assert tier_health.error_line(rec.kind, rec.error).startswith("Error: Cannot read")
