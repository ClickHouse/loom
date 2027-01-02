"""run_go_monorepo_delta.sh enumerates module directories losslessly.

A directory whose name ends in a newline is a module like any other: `$(dirname ...)`
drops that newline, the module's `cd` misses, and the worker advances the watermark with
no delta for it. The selected modules reach the harness NUL-separated for the same
reason: a newline-joined variable cannot carry such a directory. go, scip-go and the
converter are stubs; git runs for real.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from server.code.app.index.output_mask import Unmasked
from server.code.workers import scip_go_delta as w

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_go_monorepo_delta.sh"
)

_FAKE_GO = """#!/usr/bin/env bash
# `go mod download` fails in the directory GO_FAILS_AT names, when one is set; GO_CALLS
# gets each call.
[[ -n "${GO_CALLS:-}" ]] && echo "go $*" >>"$GO_CALLS"
if [[ -n "${GO_FAILS_AT:-}" && "$PWD" == *"$GO_FAILS_AT" ]]; then
  echo "dial tcp: connection refused"
  exit 1
fi
exit 0
"""

_FAKE_SCIP_GO = """#!/usr/bin/env bash
# The directory the indexer ran in, NUL-separated: a module name may hold any byte. It
# fails in the directory SCIP_GO_FAILS_AT names, when one is set.
printf '%s\\0' "$PWD" >>"$INDEXED"
[[ -n "${SCIP_GO_FAILS_AT:-}" && "$PWD" == *"$SCIP_GO_FAILS_AT" ]] && exit 1
while [[ $# -gt 0 ]]; do [[ "$1" == --output ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
# The path filter runs for real; the converter's last argument is the delta it writes,
# which holds the module's path prefix (a write that fails fails it, as it does the
# converter). DELETED gets the deletions it tombstones, CHANGED the files it converts.
case "${1-}" in
  *utf8_paths.py) exec "$REAL_PYTHON" "$@" ;;
esac
out=${!#}
while [[ $# -gt 0 ]]; do
  if [[ "$1" == --path-prefix ]]; then printf '%s' "$2" >"$out" || exit 1; fi
  [[ "$1" == --deleted-files && -n "${DELETED:-}" ]] && cat "$2" >>"$DELETED"
  [[ "$1" == --changed-files && -n "${CHANGED:-}" ]] && cat "$2" >>"$CHANGED"
  shift
done
"""

_FAKE_UPLOADER = """#!/usr/bin/env bash
# The path filter runs for real; each converter call appends a line to UPLOADS, in the
# order the harness uploads its batches: the path prefix (`.` for none), `full` for a full
# index, and the files the batch deletes. With RETIRE_FAILS set, a batch that deletes
# files fails.
case "${1-}" in
  *utf8_paths.py) exec "$REAL_PYTHON" "$@" ;;
esac
line=upload prefix='' deleted=()
while [[ $# -gt 0 ]]; do
  [[ "$1" == --path-prefix ]] && prefix=$2
  [[ "$1" == --full ]] && full=1
  [[ "$1" == --deleted-files ]] && mapfile -t -d '' deleted <"$2"
  shift
done
line+=" ${prefix:-.}${full:+ full}"
if ((${#deleted[@]})); then
  printf -v list ' %s' "${deleted[@]}"
  line+=" deletes$list"
fi
echo "$line" >>"$UPLOADS"
[[ -n "${RETIRE_FAILS:-}" ]] && ((${#deleted[@]})) && exit 1
exit 0
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path, members: list[str]) -> Path:
    repo = tmp_path / "repo"
    for member in members:
        root = repo / member if member else repo
        root.mkdir(parents=True, exist_ok=True)
        (root / "go.mod").write_text("module example.com/x\n\ngo 1.22\n")
        (root / "main.go").write_text("package main\n\nfunc main() {}\n")
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _stubs(tmp_path: Path, python: str) -> Path:
    """The directory of the go, scip-go and converter (`python`) stubs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("go", _FAKE_GO), ("scip-go", _FAKE_SCIP_GO), ("python", python)):
        dest = bin_dir / name
        dest.write_text(body)
        dest.chmod(0o755)
    return bin_dir


def _run(
    tmp_path: Path, repo: Path, extra_env: dict[str, str] | None = None, base: str = "--full"
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = _stubs(tmp_path, _FAKE_PYTHON)
    indexed = tmp_path / "indexed"
    indexed.unlink(missing_ok=True)
    out_dir = tmp_path / "deltas"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "INDEXED": str(indexed),
        "DELTA_OUT_DIR": str(out_dir),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": sys.executable,
        "SCIP_GO": str(bin_dir / "scip-go"),
        "MIN_GO_FILES": "1",
        "JOBS": "1",
        **(extra_env or {}),
    }
    env.pop("MODULES", None)
    env.pop("MODULES_FILE", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), base, _git(repo, "rev-parse", "HEAD")],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        errors="surrogateescape",
    )
    return proc, indexed


def _indexed_dirs(indexed: Path, repo: Path) -> list[str]:
    """The directories scip-go ran in, relative to the checkout: a module the harness
    never reached is one this list lacks, and a name cut at a newline names a directory
    git does not hold."""
    if not indexed.exists():
        return []
    dirs = []
    for raw in indexed.read_bytes().split(b"\0"):
        if not raw:
            continue
        dirs.append(os.path.relpath(os.fsdecode(raw), str(repo)))
    return sorted(dirs)


def test_a_module_directory_ending_in_a_newline_is_indexed(tmp_path: Path) -> None:
    """`${m%/*}` keeps the newline `$(dirname ...)` strips: the module is indexed, not
    skipped, and the pass writes its delta."""
    weird = "svc/e\n"
    repo = _repo(tmp_path, ["", "svc/api", weird])
    proc, indexed = _run(tmp_path, repo)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == [".", "svc/api", weird]
    assert (tmp_path / "deltas" / "svc%2Fe%0A.json").read_text() == weird


def test_each_module_writes_its_delta_under_a_name_no_other_directory_has(
    tmp_path: Path,
) -> None:
    """`a/b` and `a__b` both change in one window and run one after the other: with `/`
    written as `__`, both deltas were `a__b.json`, the second overwrote the first, and the
    worker ended both modules' marks and retries with one delta read. The name is the
    directory with each byte outside `A-Za-z0-9._+@~-` written `%XX`, `%` and `/` included,
    so it reads back as the one directory that wrote it."""
    modules = ["a/b", "a__b", "a%2Fb", "a b"]
    repo = _repo(tmp_path, modules)
    base = _git(repo, "rev-parse", "HEAD")
    for m in modules:
        (repo / m / "main.go").write_text("package main\n\nfunc main() { println() }\n")
    _commit(repo, "edit")
    proc, indexed = _run(tmp_path, repo, base=base)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == sorted(modules)
    deltas = {p.name: p.read_text() for p in (tmp_path / "deltas").glob("*.json")}
    assert deltas == {
        "a%2Fb.json": "a/b",
        "a__b.json": "a__b",
        "a%252Fb.json": "a%2Fb",
        "a%20b.json": "a b",
    }
    assert {w._output_module(Path(name), modules) for name in deltas} == set(modules)


@pytest.mark.parametrize(
    "long_dir", ["svc/" + "模" * 30, "/".join(["module"] * 40)], ids=["non-ASCII", "nested"]
)
def test_a_module_whose_name_is_too_long_for_a_file_writes_its_delta_by_digest(
    tmp_path: Path, long_dir: str
) -> None:
    """A delta's name spells the whole module path, each `/` and each non-ASCII byte in
    three bytes, and the converter first writes `.<name>.json.partial`: past 241 bytes that
    passes a file name's 255, the write fails, and the harness with it on every run. Such a
    module's delta is `=` and the SHA-256 of its directory, which no other name spells, and
    the worker reads it back against the run's modules."""
    modules = ["svc", long_dir]
    repo = _repo(tmp_path, modules)
    proc, indexed = _run(tmp_path, repo)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == sorted(modules)
    deltas = {p.name: p.read_text() for p in (tmp_path / "deltas").glob("*.json")}
    digest = hashlib.sha256(long_dir.encode()).hexdigest()
    assert deltas == {"svc.json": "svc", f"={digest}.json": long_dir}
    assert {w._output_module(Path(name), modules) for name in deltas} == set(modules)
    assert w._output_module(Path(f"={digest}.json"), ["svc"]) == ""


def test_a_module_with_nothing_to_build_is_marked_beside_the_deltas(tmp_path: Path) -> None:
    """A module the window did not change gets an empty `<name>.skip` beside the deltas,
    named as its delta would be, a token or a digest. The worker reads the module as
    accounted for from it: the output it reads holds only the job's last MiB, which can cut
    an early `skip` line."""
    long_dir = "/".join(["module"] * 40)
    modules = ["lib", "svc", long_dir]
    repo = _repo(tmp_path, modules)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "lib" / "main.go").write_text("package main\n\nfunc main() { println() }\n")
    _commit(repo, "edit lib")
    proc, _ = _run(tmp_path, repo, base=base)
    assert proc.returncode == 0, proc.stderr
    assert "skip svc (no Go change in window)" in proc.stdout
    out = tmp_path / "deltas"
    digest = hashlib.sha256(long_dir.encode()).hexdigest()
    assert sorted(os.listdir(out)) == sorted(["lib.json", "svc.skip", f"={digest}.skip"])
    assert {w._output_module(Path(name), modules) for name in os.listdir(out)} == set(modules)


def test_a_module_that_fails_leaves_a_marker_of_the_step_that_failed(tmp_path: Path) -> None:
    """A module whose `go mod download` or scip-go fails leaves an empty `<name>.download`
    or `<name>.scip-go` beside the deltas: the worker counts the failure from it when the
    job's last MiB, the output it reads, no longer holds the module's line."""
    repo = _repo(tmp_path, ["lib", "svc/api", "svc/web"])
    proc, _ = _run(tmp_path, repo, {"GO_FAILS_AT": "svc/api", "SCIP_GO_FAILS_AT": "svc/web"})
    assert proc.returncode == 0, proc.stderr
    assert "skip svc/web: scip-go failed" in proc.stderr
    out = sorted(os.listdir(tmp_path / "deltas"))
    assert out == ["lib.json", "svc%2Fapi.download", "svc%2Fweb.scip-go"]


def test_selected_modules_reach_the_harness_nul_separated(tmp_path: Path) -> None:
    """The worker's list arrives in a NUL-separated file: a newline-joined `MODULES`
    cannot carry a directory that ends in a newline, so the harness reads none of the
    module and the worker advances the watermark without its delta."""
    weird = "svc/e\n"
    repo = _repo(tmp_path, ["", "svc/api", weird])
    modules = tmp_path / "selected"
    modules.write_bytes(b"svc/api\0" + weird.encode() + b"\0")
    proc, indexed = _run(tmp_path, repo, {"MODULES_FILE": str(modules)})
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == ["svc/api", weird]


# Every shape a directory can take against the failure line's own framing: a line break,
# the escape character, the text the worker splits the line at, and a name the retry
# classifier reads.
_FAILING_DIRS = [
    "svc/e\n",
    "svc/b\\n",
    "svc/c\r\\",
    "services/a: scip-go failed/b",
    "svc/d: go mod download failed",
    "svc/h: 410 gone",
    'svc/q"uote',
    "svc/sp ace",
    "svc/p%41",
]


@pytest.mark.parametrize("weird", _FAILING_DIRS)
def test_a_failed_module_directory_is_named_whole(tmp_path: Path, weird: str) -> None:
    """The failure line names the module's directory whatever bytes it holds: the worker
    reads it back to record the failure and keep the retry, and a name cut anywhere is
    none of the run's modules, so the watermark would advance past it. The directory is
    written as a token that cannot hold the line's own delimiter or a line break."""
    repo = _repo(tmp_path, ["svc/api", weird])
    proc, _ = _run(tmp_path, repo, {"GO_FAILS_AT": weird.split("/", 1)[1]})
    assert proc.returncode == 0, proc.stderr
    printed = Unmasked(os.fsencode(proc.stdout + proc.stderr))
    assert printed.module_dirs() == ([weird], [])
    shown_broken, shown_unreachable = printed.module_failures()
    assert len(shown_broken) == 1 and not shown_unreachable
    assert "connection refused" in shown_broken[0]
    # the worker's own lines spell the directory as the harness does
    assert shown_broken[0].startswith(f"{w._dir_token(weird)}: go mod download failed")


def test_a_module_directory_that_is_not_utf8_is_left_out(tmp_path: Path) -> None:
    """No tier holds a row under a name that is not UTF-8, so the listing drops the module
    with a warning and the pass indexes the others."""
    weird = os.fsdecode(b"svc/n\xff")
    repo = _repo(tmp_path, ["svc/api", weird])
    proc, indexed = _run(tmp_path, repo)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == ["svc/api"]
    assert "skipping a path that is not UTF-8" in proc.stderr


def test_a_directory_cannot_forge_a_failure_line_in_the_other_lines(tmp_path: Path) -> None:
    """A module that built is named in `done <dir>`: a directory holding a line break and
    a failure line must not read as a second module's failure."""
    weird = "svc/g\nskip bad: scip-go failed: forged"
    repo = _repo(tmp_path, ["svc/api", weird])
    proc, _ = _run(tmp_path, repo)
    assert proc.returncode == 0, proc.stderr
    printed = Unmasked(os.fsencode(proc.stdout + proc.stderr))
    assert printed.module_failures() == ([], [])
    assert printed.module_dirs() == ([], [])


@pytest.mark.parametrize("listing", ["empty", "failed"])
def test_a_failed_go_file_listing_fails_the_run_where_an_empty_one_skips(
    tmp_path: Path, listing: str
) -> None:
    """A module with no Go file is skipped as empty, and the worker ends its marks and
    its retry. A listing git could not read (here an index cut short) fails the run
    instead: read as no Go file, it would skip the module the same way while nothing
    built it."""
    repo = _repo(tmp_path, ["svc/api"])
    modules = tmp_path / "selected"
    modules.write_bytes(b"svc/api\0")
    if listing == "empty":
        _git(repo, "rm", "-q", "svc/api/main.go")
    else:
        (repo / ".git" / "index").write_bytes(b"DIRC")
    proc, indexed = _run(tmp_path, repo, {"MODULES_FILE": str(modules)})
    assert _indexed_dirs(indexed, repo) == []
    if listing == "empty":
        assert proc.returncode == 0, proc.stderr
        assert "skip svc/api (0 go files)" in proc.stdout
        # the worker reads the module as accounted for, with nothing to build
        assert os.listdir(tmp_path / "deltas") == ["svc%2Fapi.skip"]
    else:
        assert proc.returncode != 0
        # the module's first listing, of its nested modules, fails first
        assert "svc/api: git ls-files of its nested modules failed" in proc.stderr, proc.stderr
        assert "go files)" not in proc.stdout


# A `grep` that fails the harness's count of a list's names: one that cannot read it, and
# one that prints no count.
_FAILED_COUNTS = {"grep error": "exit 2", "no count": "exit 0"}


def _failing_grep(tmp_path: Path, failure: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "grep").write_text(f"#!/usr/bin/env bash\n{_FAILED_COUNTS[failure]}\n")
    (bin_dir / "grep").chmod(0o755)


@pytest.mark.parametrize("failure", sorted(_FAILED_COUNTS))
@pytest.mark.parametrize("mode", ["upload", "full", "window"])
def test_a_failed_count_of_a_module_s_go_files_fails_the_run(
    tmp_path: Path, mode: str, failure: str
) -> None:
    """`grep -c` counts the module's own Go files: it exits 1 for none, a count of 0, and 2
    when it cannot read the list. Read as 0, a failed count skipped the module in a full
    run, from whose `.skip` the worker reads it as built, and an upload sent no batch of it;
    a window wrote its delta from an empty index, which retires each file the window
    changed. The run fails instead, with no batch, delta or marker."""
    repo = _repo(tmp_path, ["svc/api"])
    _failing_grep(tmp_path, failure)
    if mode == "upload":
        proc, uploads, indexed = _upload(tmp_path, repo)
        assert uploads == []
    else:
        base = _git(repo, "rev-parse", "HEAD")
        if mode == "window":
            (repo / "svc" / "api" / "main.go").write_text("package main\n\nvar X = 1\n")
            _commit(repo, "edit")
        proc, indexed = _run(tmp_path, repo, base=base if mode == "window" else "--full")
        assert os.listdir(tmp_path / "deltas") == []
    assert proc.returncode != 0
    assert "svc/api: counting its Go files failed" in proc.stderr, proc.stdout + proc.stderr
    assert _indexed_dirs(indexed, repo) == []


@pytest.mark.parametrize("listing", ["no go.mod", "failed"])
def test_a_failed_go_mod_listing_fails_the_run_where_none_runs_no_module(
    tmp_path: Path, listing: str
) -> None:
    """A checkout without a `go.mod` runs no module. A listing of them git could not read
    (here a git that fails that call alone) fails the run instead: read as no module, the
    harness ran the checkout as one root module, and the worker took each of its modules
    as built with none of them run."""
    import shutil

    if listing == "no go.mod":
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "main.go").write_text("package main\n")
        _git(tmp_path, "init", "-q", str(repo))
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    else:
        repo = _repo(tmp_path, ["svc/api", "svc/web"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_text(
        "#!/usr/bin/env bash\n"
        '[[ "$*" == *"**/go.mod"* && -n "${GIT_FAILS_GO_MODS:-}" ]] && exit 128\n'
        f'exec {shutil.which("git")} "$@"\n'
    )
    fake_git.chmod(0o755)
    fails = {"GIT_FAILS_GO_MODS": "1"} if listing == "failed" else {}
    proc, indexed = _run(tmp_path, repo, fails)
    assert _indexed_dirs(indexed, repo) == []
    assert not list((tmp_path / "deltas").glob("*.json"))
    if listing == "failed":
        assert proc.returncode != 0
        assert "git ls-files of the checkout's go.mod files failed" in proc.stderr, proc.stderr
    else:
        assert proc.returncode == 0, proc.stderr
        assert "done" not in proc.stdout


@pytest.mark.parametrize("window", ["upper-case suffix", "last Go file deleted"])
def test_a_window_reaches_a_module_left_with_no_file_go_compiles(
    tmp_path: Path, window: str
) -> None:
    """A module the window reaches but that holds no file the Go toolchain compiles (exactly
    `.go`) is not built: its delta comes from an empty index, with no `go mod download` or
    scip-go run, and tombstones the window's deletions. The window reaches a module whose
    only Go file is `active.GO` by an edit to it (the suffix in either case, as
    `owns_path` reads it), and one whose last Go file it deleted by the deletion. Skipped as
    "0 go files", either module read as accounted for, and the worker ended its marks and
    its retry with no delta of it; built, the first could fail scip-go on every pass. A
    full run still skips such a module, with nothing to tombstone."""
    repo = _repo(tmp_path, ["svc"])
    if window == "upper-case suffix":
        _git(repo, "mv", "svc/main.go", "svc/active.GO")
        base = _commit(repo, "rename")
        (repo / "svc" / "active.GO").write_text("package main\n\nfunc main() { println() }\n")
    else:
        base = _git(repo, "rev-parse", "HEAD")
        _git(repo, "rm", "-q", "svc/main.go")
    _commit(repo, window)
    deleted, go_calls = tmp_path / "deleted", tmp_path / "go_calls"
    env = {"DELETED": str(deleted), "GO_CALLS": str(go_calls)}
    proc, indexed = _run(tmp_path, repo, env, base=base)
    assert proc.returncode == 0, proc.stderr
    assert "go files)" not in proc.stdout
    assert (tmp_path / "deltas" / "svc.json").read_text() == "svc"
    assert _indexed_dirs(indexed, repo) == [] and not go_calls.exists()
    expected = b"" if window == "upper-case suffix" else b"svc/main.go\0"
    assert deleted.read_bytes() == expected
    (tmp_path / "deltas" / "svc.json").unlink()
    proc, indexed = _run(tmp_path, repo, env)
    assert proc.returncode == 0, proc.stderr
    assert "skip svc (0 go files)" in proc.stdout
    assert os.listdir(tmp_path / "deltas") == ["svc.skip"]
    assert _indexed_dirs(indexed, repo) == [] and not go_calls.exists()


def test_a_module_counts_only_its_own_go_files(tmp_path: Path) -> None:
    """The root module holds no `.go` file of its own: `vendor/m/a.go` is its vendor tree,
    and `sub/e.go` and `sub/vendor/q/d.go` are the nested module `sub`'s. Counted as its
    own, they made it build, running `go mod download` and scip-go over a module of no
    package. A full run skips it, and a window that reaches it through its vendor tree
    writes its delta from an empty index, while `sub` builds."""
    repo = tmp_path / "repo"
    for path in ("go.mod", "vendor/m/a.go", "sub/go.mod", "sub/e.go", "sub/vendor/q/d.go"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(
            "module example.com/m\n" if path.endswith("go.mod") else "package m\n"
        )
    _git(tmp_path, "init", "-q", str(repo))
    base = _commit(repo, "init")
    go_calls = tmp_path / "go_calls"
    proc, indexed = _run(tmp_path, repo, {"GO_CALLS": str(go_calls)})
    assert proc.returncode == 0, proc.stderr
    assert "skip . (0 go files)" in proc.stdout
    assert _indexed_dirs(indexed, repo) == ["sub"]
    assert sorted(os.listdir(tmp_path / "deltas")) == [".skip", "sub.json"]
    (repo / "vendor" / "m" / "a.go").write_text("package m\n\nvar X = 1\n")
    _commit(repo, "edit the vendor tree")
    go_calls.unlink()
    proc, indexed = _run(tmp_path, repo, {"GO_CALLS": str(go_calls)}, base=base)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == [] and not go_calls.exists()
    assert (tmp_path / "deltas" / ".json").read_text() == ""


@pytest.mark.parametrize("left", ["a/b/e.go", "a/vendor/q/d.go", "a/b/vendor/q/d.go"])
def test_a_module_counts_none_of_the_files_a_nested_module_or_vendor_tree_holds_at_any_depth(
    tmp_path: Path, left: str
) -> None:
    """The window deletes `main.go`, the root module's last file of its own, and leaves a
    `.go` file two or more directories down: in the module `a/b`, or in a vendor tree below
    the root or below `a/b`. A pathspec without the `glob` magic lets `*` match `/`, so
    `*/go.mod` lists `a/b/go.mod` and `:!:*/vendor/*` leaves out both vendor trees: the
    root counts no file, is not built (no `go mod download`, no scip-go run in it), and its
    delta, from an empty index, tombstones `main.go`."""
    repo = tmp_path / "repo"
    for path in ("go.mod", "main.go", "a/b/go.mod", left):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(
            "module example.com/m\n" if path.endswith("go.mod") else "package m\n"
        )
    _git(tmp_path, "init", "-q", str(repo))
    base = _commit(repo, "init")
    _git(repo, "rm", "-q", "main.go")
    _commit(repo, "delete the root's last file")
    deleted, go_calls = tmp_path / "deleted", tmp_path / "go_calls"
    modules = tmp_path / "selected"
    modules.write_bytes(b".\0")
    env = {"DELETED": str(deleted), "GO_CALLS": str(go_calls), "MODULES_FILE": str(modules)}
    proc, indexed = _run(tmp_path, repo, env, base=base)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == [] and not go_calls.exists()
    assert (tmp_path / "deltas" / ".json").read_text() == ""
    assert deleted.read_bytes() == b"main.go\0"
    proc, indexed = _run(tmp_path, repo, {"MODULES_FILE": str(modules)})
    assert proc.returncode == 0, proc.stderr
    assert "skip . (0 go files)" in proc.stdout
    assert _indexed_dirs(indexed, repo) == []


@pytest.mark.parametrize("edit", [True, False], ids=["edits svc", "removes the go.mod only"])
def test_a_module_converts_the_files_a_go_mod_deleted_below_it_hands_to_it(
    tmp_path: Path, edit: bool
) -> None:
    """The window deletes `svc/go.mod`, and the root module now holds `svc/main.go` and
    `svc/util.go`: they build against the root's `go.mod`, whose module set and dependency
    versions shape their edges, so the root's run converts both, the one the window left
    as it was too. Without a Go change in the window the root still builds them, where it
    was skipped with nothing to build. `svc/sub` stays a module of its own, and
    `svc/vendor/` is a vendor tree: neither's file is the root's."""
    repo = tmp_path / "repo"
    files = ("go.mod", "main.go", "svc/go.mod", "svc/main.go", "svc/util.go")
    for path in (*files, "svc/sub/go.mod", "svc/sub/x.go", "svc/vendor/v/v.go"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(
            "module example.com/m\n" if path.endswith("go.mod") else "package m\n"
        )
    _git(tmp_path, "init", "-q", str(repo))
    base = _commit(repo, "init")
    _git(repo, "rm", "-q", "svc/go.mod")
    if edit:
        (repo / "svc" / "main.go").write_text("package m\n\nfunc New() {}\n")
    _commit(repo, "the root holds svc")
    changed, modules = tmp_path / "changed", tmp_path / "selected"
    modules.write_bytes(b".\0")
    proc, indexed = _run(
        tmp_path, repo, {"CHANGED": str(changed), "MODULES_FILE": str(modules)}, base=base
    )
    assert proc.returncode == 0, proc.stderr
    assert "skip" not in proc.stdout
    assert _indexed_dirs(indexed, repo) == ["."]
    assert sorted(set(filter(None, changed.read_bytes().split(b"\0")))) == [
        b"svc/main.go",
        b"svc/util.go",
    ]


def _tree(tmp_path: Path, paths: list[str]) -> Path:
    """A repository holding `paths`, a `go.mod` naming a module and any other a package
    clause, committed."""
    repo = tmp_path / "repo"
    for path in paths:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(
            "module example.com/m\n" if path.endswith("go.mod") else "package m\n"
        )
    _git(tmp_path, "init", "-q", str(repo))
    _commit(repo, "init")
    return repo


def _upload(
    tmp_path: Path, repo: Path, extra_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    """The harness in upload mode over the checkout's HEAD, and the batches it uploaded,
    in order, as `_FAKE_UPLOADER` logs them."""
    bin_dir = _stubs(tmp_path, _FAKE_UPLOADER)
    indexed, uploads = tmp_path / "indexed", tmp_path / "uploads"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "INDEXED": str(indexed),
        "UPLOADS": str(uploads),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": sys.executable,
        "SCIP_GO": str(bin_dir / "scip-go"),
        "LOOM_API_KEY": "writer",
        "JOBS": "1",
    }
    for name in ("DELTA_OUT_DIR", "MODULES", "MODULES_FILE"):
        env.pop(name, None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "http://loom.invalid", "o", "n"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return proc, (uploads.read_text().splitlines() if uploads.exists() else []), indexed


def _remove_module_a(repo: Path) -> None:
    """The branch deletes `a/go.mod`, keeps `a/x.go` as it was and edits `b/y.go`."""
    _git(repo, "rm", "-q", "a/go.mod")
    (repo / "b" / "y.go").write_text("package m\n\nfunc Y() {}\n")
    _commit(repo, "remove module a")


@pytest.mark.parametrize("selected", [False, True], ids=["every module", "b selected"])
def test_an_upload_retires_the_go_files_a_removed_module_leaves_in_no_module(
    tmp_path: Path, selected: bool
) -> None:
    """`a/go.mod` and `b/go.mod`, no root module, and the branch removes `a`'s. The upload
    runs `b`, whose batch lists only its own files, and no build compiles a file no
    module holds: the rows `a`'s build wrote for `a/x.go` would read as current once
    `b`'s batch moved the watermark past them. A batch from an empty index goes first and
    deletes each Go file no module holds, the suffix in either case, as the native worker
    retires them, whatever modules the run selects. `a/README.md` is no Go file."""
    repo = _tree(tmp_path, ["a/go.mod", "a/README.md", "a/old.GO", "a/x.go", "b/go.mod", "b/y.go"])
    _remove_module_a(repo)
    env: dict[str, str] = {}
    if selected:
        (tmp_path / "selected").write_bytes(b"b\0")
        env["MODULES_FILE"] = str(tmp_path / "selected")
    proc, uploads, indexed = _upload(tmp_path, repo, env)
    assert proc.returncode == 0, proc.stderr
    assert uploads == ["upload . deletes a/old.GO a/x.go", "upload b full"]
    assert _indexed_dirs(indexed, repo) == ["b"]


def test_an_upload_runs_the_files_a_removed_module_hands_to_the_root_module_with_it(
    tmp_path: Path,
) -> None:
    """Under a root module, removing `a/go.mod` hands `a/x.go` to the root, whose full run
    converts it with its other files: every Go file is in a module, and no batch deletes
    one."""
    repo = _tree(tmp_path, ["go.mod", "main.go", "a/go.mod", "a/x.go", "b/go.mod", "b/y.go"])
    _remove_module_a(repo)
    proc, uploads, indexed = _upload(tmp_path, repo)
    assert proc.returncode == 0, proc.stderr
    assert uploads == ["upload . full", "upload b full"]
    assert _indexed_dirs(indexed, repo) == [".", "b"]


@pytest.mark.parametrize("failure", ["upload", "count"])
def test_an_upload_whose_batch_of_files_in_no_module_fails_uploads_no_module(
    tmp_path: Path, failure: str
) -> None:
    """The batch that deletes the Go files no module holds fails to upload, or the count of
    them it logs fails: the run fails before it builds a module, so no batch moves the
    watermark past those files' rows."""
    repo = _tree(tmp_path, ["a/go.mod", "a/x.go", "b/go.mod", "b/y.go"])
    _remove_module_a(repo)
    env = {"RETIRE_FAILS": "1"} if failure == "upload" else {}
    if failure == "count":
        _failing_grep(tmp_path, "grep error")
    proc, uploads, indexed = _upload(tmp_path, repo, env)
    assert proc.returncode != 0
    assert uploads == ["upload . deletes a/x.go"]
    assert _indexed_dirs(indexed, repo) == []
    if failure == "count":
        assert "counting the Go files no module holds failed" in proc.stderr, proc.stderr


@pytest.mark.parametrize("mode", ["upload", "worker"])
def test_a_failed_sort_of_the_module_list_fails_the_run(tmp_path: Path, mode: str) -> None:
    """The module directories reach the run through `sort`. One that fails leaves the list
    empty: an upload then sent a batch deleting `main.go`, every Go file reading as in no
    module, and the worker's run built nothing and exited 0, so the watermark moved past
    the module. The run fails instead, with no batch and no delta."""
    repo = _tree(tmp_path, ["go.mod", "main.go"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sort").write_text("#!/usr/bin/env bash\nexit 1\n")
    (bin_dir / "sort").chmod(0o755)
    if mode == "upload":
        proc, uploads, indexed = _upload(tmp_path, repo)
        assert uploads == []
    else:
        proc, indexed = _run(tmp_path, repo)
        assert not list((tmp_path / "deltas").glob("*"))
    assert proc.returncode != 0
    assert "listing the checkout's modules failed" in proc.stderr, proc.stderr
    assert _indexed_dirs(indexed, repo) == []
