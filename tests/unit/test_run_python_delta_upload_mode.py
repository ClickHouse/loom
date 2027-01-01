"""run_python_delta.sh in upload mode indexes the namespace's git_head, not
wherever its checkout was left: it brings the checkout to git_head (from the
bare clone when it holds git_head, else the entry's checkout or an origin), stays quiet when the
watermark is already there, and leaves alone an entry the in-process python
worker owns, indexes Python's own checkout when a go/typescript worker moves the entry's,
and stops at an entry another Loom instance indexes. The server-side reads are a stub `python` that replays the identity
fields, NUL-terminated as the script's own snippet writes them; git runs for real."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from server.code.domain.index.repos import RepoConfig

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_python_delta.sh"

_FAKE_PYTHON = """#!/usr/bin/env bash
# the path-list filter and the window config are real; the converter and the identity
# query are stubbed
case "$1" in
  *utf8_paths.py | *pyright_window.py) exec python3 "$@" ;;
  -c) exec "$REAL_PYTHON" "$@" ;;
esac
if [[ "$1" == "-" ]]; then
  cat >/dev/null
  if [[ -n "${FAKE_IDENT_EXIT:-}" ]]; then echo "identity failed" >&2; exit "$FAKE_IDENT_EXIT"; fi
  cat "$FAKE_IDENT_FILE"
  exit 0
fi
echo "converter $*" >>"$CALLS"
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--changed-files" ]]; then sed 's/^/changed /' "$2" >>"$CALLS"; fi
  shift
done
"""

_FAKE_SCIP = """#!/usr/bin/env bash
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(work: Path, text: str) -> str:
    (work / "a.py").write_text(text)
    _git(work, "add", "a.py")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", text)
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path: Path) -> dict[str, object]:
    """A bare clone at c2 and a checkout cloned from it while it was at c1."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    c1 = _commit(work, "x = 1\n")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(bare), str(checkout)], check=True)
    c2 = _commit(work, "x = 2\n")
    _git(work, "push", "-q", str(bare), "main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("python", _FAKE_PYTHON), ("scip-python", _FAKE_SCIP)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    return {
        "c1": c1,
        "c2": c2,
        "bare": bare,
        "checkout": checkout,
        "bin": bin_dir,
        "calls": tmp_path / "calls",
        "tmp": tmp_path,
    }


def _script(r: dict[str, object], **extra: str) -> subprocess.CompletedProcess[str]:
    """The script in upload mode against the stub `python`, with `extra` in its env."""
    env = {
        **os.environ,
        "CALLS": str(r["calls"]),
        "PYTHON": str(Path(str(r["bin"])) / "python"),
        "SCIP_PYTHON": str(Path(str(r["bin"])) / "scip-python"),
        "LOOM_API_KEY": "k",
        "REAL_PYTHON": sys.executable,
        **extra,
    }
    env.pop("DELTA_OUT", None)
    return subprocess.run(
        ["bash", str(_SCRIPT), str(r["checkout"]), "http://loom", "org", "code-x"],
        env=env,
        cwd=str(r["tmp"]),
        capture_output=True,
        text=True,
        preexec_fn=lambda: os.umask(0o022),
    )


def _replay(r: dict[str, object], text: str) -> dict[str, str]:
    """The env that makes the stub `python` answer the identity read with `text`."""
    path = Path(str(r["tmp"])) / "ident"
    path.write_text(text)
    return {"FAKE_IDENT_FILE": str(path)}


def _ident(r: dict[str, object], *fields: str) -> dict[str, str]:
    """The env that makes the stub answer with `fields`, each ending in a NUL. The last,
    why Python must not move its own checkout, is empty unless given."""
    fields = (*fields, "") if len(fields) == 7 else fields
    return _replay(r, "".join(f"{f}\0" for f in fields))


def _run(
    r: dict[str, object], *, wm: str, head: str, bare: str, owner: str = "manual", own: str = ""
) -> tuple[str, str]:
    done = _script(r, **_ident(r, "org", "code-x", wm, head, bare, owner, own))
    done.check_returncode()
    out = done.stdout
    calls = Path(str(r["calls"]))
    return out, calls.read_text() if calls.exists() else ""


@pytest.mark.parametrize("source", ["bare", "origin"])
def test_a_stale_checkout_is_brought_to_git_head_before_indexing(repos, source: str) -> None:
    bare = str(repos["bare"]) if source == "bare" else str(repos["bare"]) + "-unreadable"
    out, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=bare)
    assert "current" not in out
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c2"]
    assert f"--commit {repos['c2']} --base {repos['c1']}" in calls
    assert "changed a.py" in calls


def test_the_watermark_at_git_head_is_current_wherever_the_checkout_sits(repos) -> None:
    out, calls = _run(repos, wm=str(repos["c2"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    assert f"python tier current at {repos['c2']}" in out
    assert calls == ""


def test_an_entry_the_worker_owns_is_left_to_the_worker(repos) -> None:
    out, calls = _run(
        repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]), owner="worker"
    )
    assert "worker owns the python tier" in out
    assert calls == ""
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]


@pytest.mark.parametrize(("made", "readable"), [(True, True), (False, True), (False, False)])
def test_a_python_tier_beside_a_go_or_typescript_one_indexes_its_own_checkout(
    repos, made: bool, readable: bool
) -> None:
    """A Go or TypeScript worker moves the entry's checkout, so the pass indexes Python's
    own checkout at git_head, as the Python worker would, and leaves the entry's where it
    was. A first pass starts that checkout empty and fetches from the bare clone, or from
    the entry's checkout's origin when the bare clone cannot be read."""
    own = Path(str(repos["checkout"]) + ".python")
    if made:
        subprocess.run(["git", "clone", "-q", str(repos["bare"]), str(own)], check=True)
        _git(own, "checkout", "-q", str(repos["c1"]))
    bare = str(repos["bare"]) if readable else str(repos["bare"]) + "-unreadable"
    out, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=bare, own=str(own))
    assert "belongs to" not in out
    assert _git(own, "rev-parse", "HEAD") == repos["c2"]
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]
    assert f"--source-root {own.resolve()}" in calls
    assert f"--commit {repos['c2']} --base {repos['c1']}" in calls
    assert "changed a.py" in calls


@pytest.mark.parametrize("folder", ["own", "entry"])
def test_a_folder_inside_another_checkout_is_left_alone(repos, folder: str) -> None:
    """Git run in a folder that is no checkout of its own reaches the repository around it,
    and the forced checkout would switch that one and drop its edits. The pass stops first,
    whether the folder is Python's own checkout or the entry's."""
    outer = Path(str(repos["checkout"]))
    inner = outer / "python"
    inner.mkdir()
    (inner / "notes.txt").write_text("not a checkout\n")
    (outer / "a.py").write_text("edited\n")
    r = repos if folder == "own" else {**repos, "checkout": inner}
    own = str(inner) if folder == "own" else ""
    done = _script(
        r,
        **_ident(
            r,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            str(repos["bare"]),
            "manual",
            own,
        ),
    )
    assert done.returncode != 0
    assert "is not a standalone git checkout" in done.stderr
    assert _git(outer, "rev-parse", "HEAD") == repos["c1"]
    assert (outer / "a.py").read_text() == "edited\n"
    assert not Path(str(repos["calls"])).exists()


@pytest.mark.parametrize("layout", ["git file", "symlink", "worktree"])
def test_a_checkout_that_shares_another_repositorys_git_metadata_is_left_alone(
    repos, layout: str
) -> None:
    """A `.git` file, a `.git` symlink or a linked worktree is the top of its own folder but
    keeps its HEAD, index or objects in another repository, which a forced checkout there
    would rewrite. As the compiler worker does, the pass takes only a standalone `.git`."""
    outer = Path(str(repos["checkout"]))
    (outer / "a.py").write_text("edited\n")
    own = Path(str(repos["checkout"]) + ".python")
    if layout == "worktree":
        _git(outer, "worktree", "add", "-q", "--detach", str(own), str(repos["c1"]))
    else:
        own.mkdir()
        if layout == "git file":
            (own / ".git").write_text(f"gitdir: {outer / '.git'}\n")
        else:
            (own / ".git").symlink_to(outer / ".git")
    done = _script(
        repos,
        **_ident(
            repos,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            str(repos["bare"]),
            "manual",
            str(own),
        ),
    )
    assert done.returncode != 0
    assert "is not a standalone git checkout" in done.stderr
    assert _git(outer, "rev-parse", "HEAD") == repos["c1"]
    assert _git(outer, "diff", "--cached", "--name-only") == ""
    assert (outer / "a.py").read_text() == "edited\n"
    assert not Path(str(repos["calls"])).exists()


@pytest.mark.parametrize(
    "link", ["to-the-entry", "to-another-clone", "dangling", "entry-links-to-it"]
)
def test_a_linked_python_checkout_is_left_alone(repos, link: str) -> None:
    """A link at Python's own checkout, or one at the entry's that names it, would send the
    forced checkout into a tree someone edits. The pass stops before git writes."""
    entry = Path(str(repos["checkout"]))
    own = Path(f"{entry}.python")
    target = entry
    if link == "entry-links-to-it":
        entry.rename(own)
        entry.symlink_to(own, target_is_directory=True)
        target = own
    else:
        if link == "to-another-clone":
            target = Path(str(repos["tmp"])) / "someone-else"
            subprocess.run(["git", "clone", "-q", str(repos["bare"]), str(target)], check=True)
            _git(target, "checkout", "-q", str(repos["c1"]))
        own.symlink_to(
            target if link != "dangling" else Path(str(repos["tmp"])) / "gone",
            target_is_directory=True,
        )
    (target / "a.py").write_text("edited\n")
    done = _script(
        repos,
        **_ident(
            repos,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            str(repos["bare"]),
            "manual",
            str(own),
        ),
    )
    assert done.returncode != 0, done.stdout
    assert "is a link or the entry's own checkout" in done.stderr
    assert _git(target, "rev-parse", "HEAD") == repos["c1"]
    assert (target / "a.py").read_text() == "edited\n"
    assert not (Path(str(repos["tmp"])) / "gone").exists()
    assert not Path(str(repos["calls"])).exists()


@pytest.mark.parametrize("case", ["edited", "empty", "ls-fails", "newline-name"])
def test_a_python_checkout_not_known_to_be_empty_is_left_alone(repos, case: str) -> None:
    """A directory at Python's own checkout is started only when a listing that succeeded
    has no entry. The user may be unable to read it (0300), `ls` may fail for another
    reason, and `$(...)` drops a name that is only a newline."""
    if case in ("edited", "empty") and os.geteuid() == 0:
        pytest.skip("root lists every directory")
    own = Path(f"{repos['checkout']}.python")
    own.mkdir()
    name = {"empty": "", "newline-name": "\n"}.get(case, "a.py")
    if name:
        (own / name).write_text("edited\n")
    want = 0o755 if case == "newline-name" else 0o300
    extra = {}
    if case == "ls-fails":
        want = 0o750
        ls = Path(str(repos["bin"])) / "ls"
        ls.write_text("#!/bin/sh\nexit 2\n")
        ls.chmod(0o755)
        extra["PATH"] = f"{ls.parent}{os.pathsep}{os.environ['PATH']}"
    own.chmod(want)
    ident = ("org", "code-x", str(repos["c1"]), str(repos["c2"]), str(repos["bare"]))
    done = _script(repos, **_ident(repos, *ident, "manual", str(own)), **extra)
    mode = stat.S_IMODE(own.stat().st_mode)
    own.chmod(0o700)
    assert done.returncode != 0, done.stdout
    assert oct(mode) == oct(want)
    assert [p.name for p in own.iterdir()] == ([name] if name else [])
    if name:
        assert (own / name).read_text() == "edited\n"
    said = "is not a standalone git checkout" if case == "newline-name" else f"cannot list {own}"
    assert said in done.stderr
    assert not Path(str(repos["calls"])).exists()


def test_a_python_checkout_another_entry_names_is_left_alone(repos, monkeypatch, capsys) -> None:
    """The script asks the worker's rule, so an entry that works in `<checkout>.python`
    keeps its commit and its edit."""
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from server.code.domain.index import repos as repos_mod
    from tests.unit.code_fixtures import repo_config

    entry = Path(str(repos["checkout"]))
    own = Path(f"{entry}.python")
    subprocess.run(["git", "clone", "-q", str(repos["bare"]), str(own)], check=True)
    _git(own, "checkout", "-q", str(repos["c1"]))
    (own / "a.py").write_text("edited\n")
    common = {"org": "org", "git_dir": str(repos["bare"])}
    a = repo_config(**common, namespace="code-x", scip_checkout_dir=str(entry), scip_producer="go")
    b = repo_config(
        **common, namespace="code-y", scip_checkout_dir=str(own), scip_producer="typescript"
    )
    head = str(repos["c2"])
    ident = _real_ident(
        monkeypatch,
        capsys,
        a,
        others=[b],
        py_worker=False,
        wm=str(repos["c1"]),
        head=head,
        extra={TREE_KEY: f"{head}:{tree_scope(a)}:go,python"},
    )
    assert repos_mod.checkout_for(a, "python") == str(own)

    done = _script(repos, **_replay(repos, ident))

    assert done.returncode != 0, done.stdout
    assert "another entry's checkout" in done.stderr
    assert _git(own, "rev-parse", "HEAD") == repos["c1"]
    assert (own / "a.py").read_text() == "edited\n"
    assert not Path(str(repos["calls"])).exists()


def test_python_s_checkout_behind_a_link_is_the_one_the_rule_judged(
    repos, monkeypatch, capsys
) -> None:
    """A's Go checkout is `link/../app` with `link` at `real/sub`, so its Python tree is
    `real/app.python`. Read as text the path is `app.python`, which B names: the rule judges
    the first, and the pass works in that one."""
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from tests.unit.code_fixtures import repo_config

    tmp = Path(str(repos["tmp"]))
    (tmp / "real" / "sub").mkdir(parents=True)
    (tmp / "link").symlink_to(tmp / "real" / "sub", target_is_directory=True)
    Path(str(repos["checkout"])).rename(tmp / "real" / "app")
    theirs = tmp / "app.python"
    subprocess.run(["git", "clone", "-q", str(repos["bare"]), str(theirs)], check=True)
    _git(theirs, "checkout", "-q", str(repos["c1"]))
    (theirs / "a.py").write_text("edited\n")
    app, head = f"{tmp}/link/../app", str(repos["c2"])
    common = {"org": "org", "git_dir": str(repos["bare"])}
    a = repo_config(**common, namespace="code-x", scip_checkout_dir=app, scip_producer="go")
    b = repo_config(
        **common, namespace="code-y", scip_checkout_dir=str(theirs), scip_producer="typescript"
    )
    ident = _real_ident(
        monkeypatch,
        capsys,
        a,
        others=[b],
        py_worker=False,
        wm=str(repos["c1"]),
        head=head,
        extra={TREE_KEY: f"{head}:{tree_scope(a)}:go,python"},
    )

    done = _script({**repos, "checkout": app}, **_replay(repos, ident))

    assert _git(theirs, "rev-parse", "HEAD") == repos["c1"], done.stdout
    assert (theirs / "a.py").read_text() == "edited\n"
    assert done.returncode == 0, done.stderr
    assert _git(tmp / "real" / "app.python", "rev-parse", "HEAD") == head


def test_the_mirror_behind_a_link_is_the_one_the_pass_fetches_from(
    repos, monkeypatch, capsys
) -> None:
    """The entry's mirror is `link/../repo.git` with `link` at `real/sub`, so git reads
    `real/repo.git`. It alone holds git_head: neither checkout names an origin."""
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from tests.unit.code_fixtures import repo_config

    tmp, bare = Path(str(repos["tmp"])), Path(str(repos["bare"]))
    (tmp / "real" / "sub").mkdir(parents=True)
    (tmp / "link").symlink_to("real/sub", target_is_directory=True)
    entry, own = tmp / "entry", tmp / "entry.python"
    for checkout in (entry, own):
        _worker_checkout(checkout, bare, str(repos["c1"]))
    bare.rename(tmp / "real" / "repo.git")
    head = str(repos["c2"])
    cfg = repo_config(
        org="org",
        namespace="code-x",
        git_dir=f"{tmp}/link/../repo.git",
        scip_checkout_dir=str(entry),
        scip_producer="go",
    )
    ident = _real_ident(
        monkeypatch,
        capsys,
        cfg,
        py_worker=False,
        wm=str(repos["c1"]),
        head=head,
        extra={TREE_KEY: f"{head}:{tree_scope(cfg)}:go,python"},
    )

    done = _script({**repos, "checkout": entry}, **_replay(repos, ident))

    assert done.returncode == 0, done.stderr
    assert _git(own, "rev-parse", "HEAD") == head
    assert _git(entry, "rev-parse", "HEAD") == repos["c1"]


@pytest.mark.parametrize("own", [True, False], ids=["python-s-own", "the-entry-s"])
def test_a_checkout_whose_parent_s_name_ends_in_a_newline_is_the_one_that_moves(
    repos, own: bool
) -> None:
    """`work<newline>/app` and `work/app` are two clones. `$(dirname ...)` names the second
    for the first, and the forced checkout would drop the edit in it."""
    tmp, tail = Path(str(repos["tmp"])), ".python" if own else ""
    ours, theirs = tmp / "work\n" / f"app{tail}", tmp / "work" / f"app{tail}"
    for clone in (ours, theirs):
        subprocess.run(["git", "clone", "-q", str(repos["bare"]), str(clone)], check=True)
        _git(clone, "checkout", "-q", str(repos["c1"]))
    (theirs / "a.py").write_text("edited\n")
    fields = ("org", "code-x", str(repos["c1"]), str(repos["c2"]), str(repos["bare"]), "manual")

    done = _script(
        repos if own else {**repos, "checkout": ours},
        **_ident(repos, *fields, str(ours) if own else ""),
    )

    assert (theirs / "a.py").read_text() == "edited\n", done.stdout
    assert _git(theirs, "rev-parse", "HEAD") == repos["c1"]
    assert done.returncode == 0, done.stderr
    assert _git(ours, "rev-parse", "HEAD") == repos["c2"]


def _lib(cwd: Path, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    lib = _SCRIPT.with_name("lib.sh")
    return subprocess.run(
        ["bash", "-c", f'source "{lib}"; {script}', "_", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, "CDPATH": str(cwd / "elsewhere")},
    )


@pytest.mark.parametrize(
    ("given", "want"),
    [
        ("link/../app", "real/app"),
        ("link/../app/", "real/app"),
        ("link/..", "real"),
        ("linked/app", "real/app"),
        ("named", "named"),
        ("named/", "named"),
        (".", "."),
        ("work\n/app", "work\n/app"),
        ("work/app\n", "work/app\n"),
        ("work/a\npp", "work/a\npp"),
        ("-dash/app", "-dash/app"),
        ("missing", ""),
        ("missing/../app", ""),
        ("a-file/../app", ""),
        ("app\n/", ""),
    ],
)
def test_a_harness_reads_a_path_as_git_does(tmp_path: Path, given: str, want: str) -> None:
    """`absolute_dir` resolves `..` after the link before it, not as text, keeps every byte
    and the last name, so a link a caller named still shows as one. It fails on a path that
    is not there, though the same path without its last newline is."""
    for name in (
        *("real/sub", "real/app", "app", "work\n/app", "work/app", "work/app\n", "work/a\npp"),
        *("-dash/app", "elsewhere/work/app"),
    ):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "a-file").write_text("")
    (tmp_path / "link").symlink_to("real/sub", target_is_directory=True)
    (tmp_path / "linked").symlink_to("real", target_is_directory=True)
    (tmp_path / "named").symlink_to("real/app", target_is_directory=True)
    root = tmp_path.resolve()
    at_root = _lib(tmp_path, 'absolute_dir A / && absolute_dir B /usr/ && printf %s "$A:$B"')
    assert at_root.stdout == "/:/usr"
    for path in (given, f"{tmp_path}/{given}"):
        done = _lib(tmp_path, 'absolute_dir DIR "$1" && printf %s "$DIR"', path)
        assert (done.returncode == 0) is bool(want)
        assert done.stdout == (os.path.normpath(f"{root}/{want}") if want else "")


def test_the_repository_of_a_folder_behind_a_link_is_the_one_git_uses(tmp_path: Path) -> None:
    """In `x/link`, which leads to `real/repo/sub`, git prints `../.git` for the common
    directory. A sandbox mounts a path by its text, and `x/link/../.git` reads as `x/.git`."""
    for repo in ("real/repo", "x"):
        (tmp_path / repo / "sub").mkdir(parents=True)
        _git(tmp_path / repo, "init", "-q")
    (tmp_path / "x" / "link").symlink_to("../real/repo/sub", target_is_directory=True)
    done = _lib(
        tmp_path, 'git_path DIR "$1" --git-common-dir && printf %s "$DIR"', f"{tmp_path}/x/link"
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == str(tmp_path.resolve() / "real" / "repo" / ".git")


def test_a_folder_is_no_checkout_for_the_clone_its_name_without_a_newline_is(
    tmp_path: Path,
) -> None:
    for name in ("clone", "clone\n", "work\n/clone"):
        (tmp_path / name).mkdir(parents=True)
    for clone in ("clone", "work\n/clone"):
        _git(tmp_path / clone, "init", "-q")
    for name, root in (("clone", True), ("work\n/clone", True), ("clone\n", False)):
        done = _lib(tmp_path, 'checkout_root "$1"', str(tmp_path / name))
        assert (done.returncode == 0) is root, done.stderr


def test_a_go_checkout_named_for_the_manual_pass_is_left_alone(repos, monkeypatch, capsys) -> None:
    """An entry that names no producer and whose tree calls for Go and Python gets the manual
    pass in the checkout the caller names. The Go worker moves its own without the entry
    lock, so the pass stops there before git writes."""
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from tests.unit.code_fixtures import repo_config

    base = Path(str(repos["tmp"])) / "entry"
    go = Path(str(repos["checkout"])).rename(f"{base}.go")
    (go / "a.py").write_text("edited\n")
    cfg = repo_config(
        org="org", namespace="code-x", git_dir=str(repos["bare"]), scip_checkout_dir=str(base)
    )
    head = str(repos["c2"])
    monkeypatch.setenv("CHECKOUT_ARG", str(go))
    ident = _real_ident(
        monkeypatch,
        capsys,
        cfg,
        py_worker=False,
        wm=str(repos["c1"]),
        head=head,
        extra={TREE_KEY: f"{head}:{tree_scope(cfg)}:go,python"},
    )

    done = _script({**repos, "checkout": go}, **_replay(repos, ident))

    assert done.returncode != 0, done.stdout
    assert "it is the go tier's checkout of org/code-x" in done.stderr
    assert _git(go, "rev-parse", "HEAD") == repos["c1"]
    assert (go / "a.py").read_text() == "edited\n"


def _worker_checkout(path: Path, bare: Path, sha: str) -> None:
    """A checkout made as the compiler worker makes one: `git init`, then one commit
    fetched from the bare clone onto `refs/loom/scip-head`. It names no origin."""
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "fetch", "-q", str(bare), f"+{sha}:refs/loom/scip-head")
    _git(path, "checkout", "-q", "--force", sha)


@pytest.mark.parametrize("own_state", ["absent", "behind"])
def test_the_python_checkout_fetches_from_the_entry_checkout_before_a_remote(
    repos, own_state: str
) -> None:
    """The workers fill both checkouts from the bare clone and give neither an origin. When
    the operator cannot read the bare clone, Python's own checkout fetches git_head from
    the entry's checkout, which holds it."""
    bare = Path(str(repos["bare"]))
    entry = bare.parent / "entry"
    _worker_checkout(entry, bare, str(repos["c2"]))
    own = Path(f"{entry}.python")
    if own_state == "behind":
        _worker_checkout(own, bare, str(repos["c1"]))
    done = _script(
        {**repos, "checkout": entry},
        **_ident(
            repos,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            f"{bare}-unreadable",
            "manual",
            str(own),
        ),
    )
    assert done.returncode == 0, done.stderr
    assert _git(own, "rev-parse", "HEAD") == repos["c2"]
    assert _git(own, "remote") == ""
    assert _git(entry, "rev-parse", "HEAD") == repos["c2"]
    assert _git(entry, "status", "--porcelain") == ""
    calls = Path(str(repos["calls"])).read_text()
    assert f"--source-root {own.resolve()}" in calls
    assert f"--commit {repos['c2']} --base {repos['c1']}" in calls


def _pass_beside(repos, entry: Path, own: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """A manual pass for the entry checked out at `entry`, both checkouts at c1 and the bare
    clone unreadable, so only the entry's origin can serve git_head."""
    _worker_checkout(own, Path(str(repos["bare"])), str(repos["c1"]))
    fields = (str(repos["c1"]), str(repos["c2"]), f"{repos['bare']}-unreadable", "manual", str(own))
    return _script({**repos, "checkout": entry}, **_ident(repos, "org", "code-x", *fields), **env)


@pytest.mark.parametrize(
    "origin",
    [
        *("{root}/repo.git", "file://{root}/repo.git", "../repo.git", "./../repo"),
        *("../with space/repo.git", "../a:b/repo.git", "link/../repo.git", "repo.git"),
    ],
)
@pytest.mark.parametrize("linked", [False, True], ids=["checkout", "link"])
def test_the_python_checkout_takes_the_entry_checkout_s_origin_when_neither_holds_git_head(
    repos, origin: str, linked: bool
) -> None:
    """Python's own checkout, made by its worker, names no origin. When neither checkout
    holds git_head and the bare clone cannot be read, it fetches from the entry's origin. Git
    reads a relative one from the entry's physical directory, also when the entry is
    configured through a link and Python's checkout lies beside that link."""
    root, checkout = Path(str(repos["tmp"])).resolve(), Path(str(repos["checkout"]))
    for name in ("with space", "a:b", "elsewhere/sub"):
        (root / name).mkdir(parents=True)
    for mirror in (
        "with space/repo.git",
        "a:b/repo.git",
        "elsewhere/repo.git",
        "checkout/repo.git",
    ):
        subprocess.run(["git", "clone", "-q", "--bare", repos["bare"], root / mirror], check=True)
    (checkout / "link").symlink_to("../elsewhere/sub", target_is_directory=True)
    (root / "aliases").mkdir()
    (root / "aliases" / "checkout").symlink_to("../checkout", target_is_directory=True)
    url = origin.format(root=root)
    _git(checkout, "remote", "set-url", "origin", url)
    entry = root / "aliases" / "checkout" if linked else checkout
    own = Path(f"{entry}.python")
    done = _pass_beside(repos, entry, own)
    assert done.returncode == 0, done.stderr
    assert _git(own, "rev-parse", "HEAD") == repos["c2"]
    relative = not origin.startswith(("{root}", "file:"))
    want = f"{checkout.resolve()}/{url}" if relative else url
    assert _git(own, "remote", "get-url", "origin") == want
    assert _git(checkout, "remote", "get-url", "origin") == url


@pytest.mark.parametrize(
    "origin",
    [
        *("https://example.invalid/repo.git", "ssh://git@example.invalid/../repo.git"),
        *("git@example.invalid:repo.git", "example.invalid:../repo.git", "file:../repo.git"),
        *("file:///srv/repo.git", "/srv/x/../repo.git", "~/repo.git", "~git/repo.git"),
    ],
)
def test_an_origin_git_reads_the_same_from_any_directory_is_taken_as_written(
    repos, origin: str
) -> None:
    """A URL, a `host:path`, an absolute path and one git expands from a home directory name
    the same repository in both checkouts. Git refuses every transport here, so nothing is
    fetched."""
    checkout = Path(str(repos["checkout"]))
    _git(checkout, "remote", "set-url", "origin", origin)
    own = Path(f"{checkout}.python")
    done = _pass_beside(repos, checkout, own, GIT_ALLOW_PROTOCOL="none")
    assert done.returncode == 128
    assert _git(own, "remote", "get-url", "origin") == origin
    assert _git(own, "rev-parse", "HEAD") == repos["c1"]


def test_the_python_checkout_stops_when_nothing_serves_git_head(repos) -> None:
    """With the bare clone unreadable, the entry's checkout behind git_head and no origin
    anywhere, the pass says so and stops before it checks out or indexes anything."""
    bare = Path(str(repos["bare"]))
    entry = bare.parent / "entry"
    _worker_checkout(entry, bare, str(repos["c1"]))
    own = Path(f"{entry}.python")
    done = _script(
        {**repos, "checkout": entry},
        **_ident(
            repos,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            f"{bare}-unreadable",
            "manual",
            str(own),
        ),
    )
    assert done.returncode == 1
    assert f"nothing serves {repos['c2']}" in done.stderr
    assert _git(entry, "rev-parse", "HEAD") == repos["c1"]
    assert not Path(str(repos["calls"])).exists()


@pytest.mark.parametrize("source", ["entry", "origin"])
def test_a_readable_mirror_without_git_head_is_passed_over_for_a_source_that_holds_it(
    repos, source: str
) -> None:
    """A bare clone a fetch behind is readable and lacks git_head. The pass skips it for
    the next source that holds the commit: the entry's checkout, else an origin."""
    bare = Path(str(repos["bare"]))
    stale = bare.parent / "stale.git"
    subprocess.run(["git", "init", "-q", "--bare", str(stale)], check=True)
    _git(stale, "fetch", "-q", str(bare), f"{repos['c1']}:refs/heads/main")
    if source == "entry":
        entry = bare.parent / "entry"
        _worker_checkout(entry, bare, str(repos["c2"]))
        target, own = Path(f"{entry}.python"), f"{entry}.python"
    else:
        entry, own = Path(str(repos["checkout"])), ""
        target = entry
    done = _script(
        {**repos, "checkout": entry},
        **_ident(
            repos,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            str(stale),
            "manual",
            own,
        ),
    )
    assert done.returncode == 0, done.stderr
    assert _git(target, "rev-parse", "HEAD") == repos["c2"]
    assert f"--commit {repos['c2']} --base {repos['c1']}" in Path(str(repos["calls"])).read_text()


def test_a_tree_without_a_python_build_file_gets_no_python_pass(repos) -> None:
    out, calls = _run(
        repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]), owner="none"
    )
    assert "no python tier" in out
    assert calls == ""
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]


def test_a_python_tier_the_entry_excludes_gets_no_pass(repos) -> None:
    out, calls = _run(
        repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]), owner="excluded"
    )
    assert "scip_excluded_producers drops the python tier" in out
    assert calls == ""
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]


def test_an_unseeded_git_head_indexes_nothing(repos) -> None:
    out, calls = _run(repos, wm="", head="", bare=str(repos["bare"]))
    assert "git_head not seeded" in out
    assert calls == ""


def test_scip_python_runs_with_the_wildcard_import_stubs_on_its_path(repos) -> None:
    """`from delta import *` with delta unresolved makes scip-python's pyright
    assert and abandon the whole index; the harness puts python_stubs/ first on
    PYTHONPATH so the import resolves."""
    scip = Path(str(repos["bin"])) / "scip-python"
    scip.write_text(
        '#!/usr/bin/env bash\necho "pythonpath $PYTHONPATH" >>"$CALLS"\n'
        + _FAKE_SCIP.split("\n", 1)[1]
    )
    _, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    line = next(c for c in calls.splitlines() if c.startswith("pythonpath "))
    first = Path(line.split(" ", 1)[1].split(":")[0])
    assert first.is_absolute() and first.name == "python_stubs"
    assert (first / "delta" / "__init__.pyi").is_file()


def _ident_snippet() -> str:
    """The Python the script runs for the entry's identity, as written in it."""
    text = _SCRIPT.read_text()
    start = text.index('"$PYTHON" - <<PYEOF\n') + len('"$PYTHON" - <<PYEOF\n')
    return text[start : text.index("\nPYEOF", start)]


def _fields(out: str) -> list[str]:
    """The identity read's fields: each ends in a NUL, so a path keeps its spaces."""
    assert out.endswith("\0"), out
    return out[:-1].split("\0")


@pytest.mark.parametrize(
    ("tree", "producer", "extras", "excluded", "py_worker", "owner"),
    [
        (["go.mod"], "", (), (), False, "none"),
        (["go.mod", "pyproject.toml"], "", (), (), False, "manual"),
        (["pyproject.toml"], "", (), (), False, "manual"),
        (["CMakeLists.txt"], "", (), (), False, "none"),
        # a Go or TypeScript entry's Python tier gets the pass, in its own checkout
        (["go.mod", "pyproject.toml"], "go", (), (), False, "manual"),
        (["go.mod", "pyproject.toml"], "go", ("python",), (), False, "manual"),
        (["package.json", "pyproject.toml"], "typescript", (), (), False, "manual"),
        (["pom.xml", "pyproject.toml"], "jvm", (), (), False, "manual"),
        (["go.mod"], "go", (), (), False, "none"),
        # a named entry runs a Python tier only when it names one or its tree calls for it
        (["CMakeLists.txt"], "clang", (), (), False, "none"),
        (["CMakeLists.txt"], "clang", (), (), True, "none"),
        (["CMakeLists.txt"], "clang", ("python",), (), False, "manual"),
        (["CMakeLists.txt", "pyproject.toml"], "clang", (), (), False, "manual"),
        (["go.mod"], "", (), (), True, "none"),
        (["go.mod", "pyproject.toml"], "", (), (), True, "worker"),
        (["go.mod", "pyproject.toml"], "go", ("python",), (), True, "worker"),
        # a tier the tree calls for runs beside the named one, unless the entry drops it
        (["go.mod", "pyproject.toml"], "go", (), (), True, "worker"),
        (["go.mod", "pyproject.toml"], "go", (), ("python",), True, "excluded"),
        (["go.mod", "pyproject.toml"], "", (), ("python",), True, "excluded"),
        (["CMakeLists.txt", "pyproject.toml"], "clang", (), ("python",), True, "excluded"),
        (["CMakeLists.txt", "pyproject.toml"], "clang", (), ("python",), False, "excluded"),
        # naming the tier beats excluding it
        (["CMakeLists.txt"], "clang", ("python",), ("python",), False, "manual"),
    ],
)
def test_the_manual_python_pass_goes_where_the_entry_and_its_tree_say(
    monkeypatch, capsys, tree, producer, extras, excluded, py_worker, owner
) -> None:
    """The Python worker takes what it owns; any other entry gets the manual pass only for
    a Python tier it runs, one it names or its tree has a build file for (its other tiers
    work in their own trees), and no entry gets it for a Python tier it excludes. Python's
    own checkout is named only where a worker that takes no entry lock moves the entry's
    (every tier but clang's)."""
    from unittest.mock import AsyncMock

    from server.code.app.index import repo_registry
    from server.code.app.index.producer_inference import TREE_KEY, infer_producers, tree_scope
    from server.code.domain.index import repos
    from server.code.store import index as store_index
    from server.core import ch
    from server.settings import settings
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        org="org",
        namespace="code-x",
        scip_producer=producer,
        scip_extra_producers=extras,
        scip_excluded_producers=excluded,
    )
    head = "a" * 40
    row = f"{head}:{tree_scope(cfg)}:{','.join(infer_producers(tree))}"
    repo = AsyncMock()
    repo.get_state.return_value = ""
    repo.get_states.return_value = {"git_head": head, TREE_KEY: row}
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(settings, "code_scip_py_delta_enabled", py_worker)
    monkeypatch.setattr(repos, "configured_repos", lambda: [cfg])
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setenv("ORG_ARG", "org")
    monkeypatch.setenv("NS_ARG", "code-x")

    exec(_ident_snippet(), {})

    fields = _fields(capsys.readouterr().out)
    assert fields[5] == owner
    own = repos.checkout_for(cfg, "python")
    moved = owner == "manual" and producer not in ("", "clang", "python")
    assert fields[6] == (os.path.abspath(own) if moved else "")


@pytest.mark.parametrize(("py_worker", "owner"), [(False, "none"), (True, "worker")])
def test_the_manual_python_pass_judges_the_head_it_builds_not_the_branch_tip(
    monkeypatch, capsys, py_worker: bool, owner: str
) -> None:
    """The pass builds git_head, so a pyproject.toml only the branch tip has gives it no
    Python tier. The Python worker builds the tip, so with it on the entry stays the worker's."""
    from unittest.mock import AsyncMock

    from server.code.app.index import gitrepo, producer_inference, repo_registry
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from server.code.domain.index import repos
    from server.code.store import index as store_index
    from server.core import ch
    from server.settings import settings
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(org="org", namespace="code-x", git_branch="main")
    head = "a" * 40
    repo = AsyncMock()
    repo.get_state.return_value = ""
    repo.get_states.return_value = {"git_head": head, TREE_KEY: f"{head}:{tree_scope(cfg)}:go"}
    tip_tree = AsyncMock(return_value=["go", "python"])
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(settings, "code_scip_py_delta_enabled", py_worker)
    monkeypatch.setattr(repos, "configured_repos", lambda: [cfg])
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value="b" * 40))
    monkeypatch.setattr(producer_inference, "commit_producers", tip_tree)
    monkeypatch.setenv("ORG_ARG", "org")
    monkeypatch.setenv("NS_ARG", "code-x")

    exec(_ident_snippet(), {})

    assert _fields(capsys.readouterr().out)[5] == owner
    assert tip_tree.await_count == (1 if py_worker else 0)


def test_the_identity_read_judges_the_head_it_reads_with_its_tree(monkeypatch, capsys) -> None:
    """The head moves from a, whose tree calls for Go alone, to b, which adds a
    pyproject.toml, right after the first read, and the Python worker is off. The snippet
    reads the head, its tree and the Python watermark in one read: it names a and gives a
    no Python pass, never a with b's tree."""
    from unittest.mock import AsyncMock

    from server.code.app.index import repo_registry
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from server.code.domain.index import repos
    from server.code.store import index as store_index
    from server.core import ch
    from server.settings import settings
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(org="org", namespace="code-x")
    a, b, scope = "a" * 40, "b" * 40, tree_scope(cfg)
    before = {"git_head": a, TREE_KEY: f"{a}:{scope}:go"}
    after = {"git_head": b, TREE_KEY: f"{b}:{scope}:go,python;{a}:{scope}:go"}
    reads: list[int] = []

    def now() -> dict[str, str]:
        reads.append(1)
        return before if len(reads) <= 2 else after  # the read(s) of the head, then the move

    repo = AsyncMock()
    repo.get_state.side_effect = lambda _o, _n, key: now().get(key, "")
    repo.get_states.side_effect = lambda _o, _n, keys: {k: v for k, v in now().items() if k in keys}
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(settings, "code_scip_py_delta_enabled", False)
    monkeypatch.setattr(repos, "configured_repos", lambda: [cfg])
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setenv("ORG_ARG", "org")
    monkeypatch.setenv("NS_ARG", "code-x")
    exec(_ident_snippet(), {})
    fields = _fields(capsys.readouterr().out)
    assert (fields[3], fields[5]) == (a, "none")


def test_the_identity_read_loads_the_repository_registry_before_listing_entries(
    monkeypatch, capsys
) -> None:
    """The script runs in a fresh process, which has not read the self-service registry:
    `configured_repos` refuses until it is read, so the snippet reads it first. The
    registry and `configured_repos` are the real ones; only the store is a stub."""
    from unittest.mock import AsyncMock

    from server.code.app.index import producer_inference, repo_registry
    from server.code.store import index as store_index
    from server.core import ch
    from server.settings import settings

    repo = AsyncMock()
    repo.get_state.return_value = ""
    repo.get_states.return_value = {"git_head": "a" * 40, "tree_producers": f"{'a' * 40}:s:"}
    monkeypatch.setattr(producer_inference, "tree_scope", lambda cfg: "s")
    repo.registry_rows.return_value = [
        {
            "org": "org",
            "namespace": "code-x",
            "repo": "acme/x",
            "git_branch": "main",
            "active": 1,
            "row_kind": "page",
            "scip_producer": "go",
        }
    ]
    monkeypatch.setattr(store_index, "CodeRepo", lambda *a: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    repo_registry.reset_for_tests()
    monkeypatch.setenv("ORG_ARG", "org")
    monkeypatch.setenv("NS_ARG", "code-x")

    try:
        exec(_ident_snippet(), {})
    finally:
        repo_registry.reset_for_tests()

    # "none" is the answer for a found entry with no Python tier; a missing one reads "manual"
    assert _fields(capsys.readouterr().out)[5] == "none"


def test_a_failed_identity_read_stops_the_script_before_indexing(repos) -> None:
    """When the identity step exits non-zero (an unreadable registry, an unreachable
    ClickHouse), the script stops: no converter runs on an empty identity line."""
    done = _script(repos, FAKE_IDENT_EXIT="1")
    calls = Path(str(repos["calls"]))
    assert done.returncode != 0
    assert "identity failed" in done.stderr
    assert "converter" not in (calls.read_text() if calls.exists() else "")


def test_an_unreadable_registry_stops_the_identity_read(monkeypatch) -> None:
    """With the registry unreadable the snippet exits non-zero and names why, rather than
    guessing which entries are configured."""
    from unittest.mock import AsyncMock

    from server.code.app.index import repo_registry
    from server.core import ch

    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=False))

    with pytest.raises(SystemExit, match=r"^run_python_delta: .*could not be read; retry$"):
        exec(_ident_snippet(), {})


def test_an_entry_another_instance_indexes_stops_the_identity_read(monkeypatch) -> None:
    """An entry whose `indexer` is `external` has no mirror and no checkout on this
    host. The snippet exits non-zero and says so, though the entry's state still names a
    head and its tree calls for a Python tier, and it reads no state for it. A failed
    identity read stops the script before it fetches or checks out
    (`test_a_failed_identity_read_stops_the_script_before_indexing`)."""
    from unittest.mock import AsyncMock

    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.code.store import index as store_index
    from server.core import ch
    from tests.unit.code_fixtures import repo_config

    repo = AsyncMock()
    repo.get_state.return_value = "a" * 40
    repo.live_paths_present.return_value = ["pyproject.toml"]
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    cfg = repo_config(org="org", namespace="code-x", indexer="external")
    monkeypatch.setattr(repos, "configured_repos", lambda: [cfg])
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setenv("ORG_ARG", "org")
    monkeypatch.setenv("NS_ARG", "code-x")

    with pytest.raises(
        SystemExit,
        match=r"^run_python_delta: .* is indexed by another Loom instance: run it on that instance$",
    ):
        exec(_ident_snippet(), {})
    repo.get_state.assert_not_called()


def _real_ident(
    monkeypatch,
    capsys,
    cfg,
    *,
    py_worker: bool,
    wm: str,
    head: str,
    extra: dict[str, str] | None = None,
    others: list[RepoConfig] | None = None,
    configured: list[RepoConfig] | None = None,
) -> str:
    """What the script's identity snippet prints for `cfg`, for the stub `python` to replay."""
    from unittest.mock import AsyncMock

    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.code.store import index as store_index
    from server.core import ch
    from server.settings import settings

    repo = AsyncMock()
    rows = {"scip_commit_py": wm, "git_head": head, **(extra or {})}
    repo.get_states.side_effect = lambda _o, _n, keys: {k: v for k, v in rows.items() if k in keys}
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(settings, "code_scip_py_delta_enabled", py_worker)
    monkeypatch.setattr(repos, "configured_repos", lambda: configured or [cfg, *(others or [])])
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setenv("ORG_ARG", cfg.org)
    monkeypatch.setenv("NS_ARG", cfg.namespace)
    capsys.readouterr()
    exec(_ident_snippet(), {})
    return capsys.readouterr().out


def _spaced_mirror(r: dict[str, object]) -> Path:
    """A bare clone at c2 under a folder whose name holds a space."""
    mirror = Path(str(r["tmp"])) / "git mirrors" / "repo.git"
    mirror.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(r["bare"]), str(mirror)], check=True)
    return mirror


def test_a_mirror_path_with_a_space_leaves_a_worker_owned_tier_to_the_worker(
    repos, monkeypatch, capsys
) -> None:
    """The bare clone sits under a folder with a space and the Python worker owns the tier.
    The script reads the owner the snippet wrote and skips. It makes no folder and indexes
    nothing."""
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        org="org",
        namespace="code-x",
        git_dir=str(_spaced_mirror(repos)),
        scip_checkout_dir=str(repos["checkout"]),
        scip_producer="go",
        scip_extra_producers=("python",),
    )
    ident = _real_ident(
        monkeypatch, capsys, cfg, py_worker=True, wm=str(repos["c1"]), head=str(repos["c2"])
    )
    env = _replay(repos, ident)
    tmp = Path(str(repos["tmp"]))
    before = set(tmp.iterdir())
    done = _script(repos, **env)
    assert done.returncode == 0, done.stderr
    assert "worker owns the python tier" in done.stdout
    assert set(tmp.iterdir()) == before
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]


def test_a_mirror_path_with_a_space_reaches_python_s_own_checkout(
    repos, monkeypatch, capsys
) -> None:
    """The bare clone and the checkouts sit under folders with a space, and only the bare
    clone holds git_head. Python's own checkout fetches it from there, and the entry's
    checkout stays where it was."""
    from tests.unit.code_fixtures import repo_config

    mirror = _spaced_mirror(repos)
    entry = Path(str(repos["tmp"])) / "code checkouts" / "entry"
    entry.parent.mkdir()
    _worker_checkout(entry, mirror, str(repos["c1"]))
    cfg = repo_config(
        org="org",
        namespace="code-x",
        git_dir=str(mirror),
        scip_checkout_dir=str(entry),
        scip_producer="go",
        scip_extra_producers=("python",),
    )
    ident = _real_ident(
        monkeypatch, capsys, cfg, py_worker=False, wm=str(repos["c1"]), head=str(repos["c2"])
    )
    done = _script({**repos, "checkout": entry}, **_replay(repos, ident))
    assert done.returncode == 0, done.stderr
    own = Path(f"{entry}.python")
    assert _git(own, "rev-parse", "HEAD") == repos["c2"]
    assert _git(own, "remote") == ""
    assert _git(entry, "rev-parse", "HEAD") == repos["c1"]
    calls = Path(str(repos["calls"])).read_text()
    assert f"--source-root {own.resolve()}" in calls
    assert f"--commit {repos['c2']} --base {repos['c1']}" in calls


@pytest.mark.parametrize("inside", [False, True], ids=["the-checkout", "one-that-holds-it"])
def test_a_namespace_no_entry_configures_moves_no_entry_s_checkout(
    repos, monkeypatch, capsys, inside: bool
) -> None:
    """The namespace keeps rows, its entry is gone. The manual pass still judges the tree it
    is given: another entry works there, or in a folder of it."""
    from tests.unit.code_fixtures import repo_config

    checkout = Path(str(repos["checkout"]))
    (checkout / "a.py").write_text("edited\n")
    theirs = checkout / "sub" if inside else checkout
    other = repo_config(
        org="org",
        namespace="code-y",
        git_dir=str(repos["bare"]),
        scip_checkout_dir=str(theirs),
        scip_producer="none",
    )
    monkeypatch.setenv("CHECKOUT_ARG", str(checkout))
    ident = _real_ident(
        monkeypatch,
        capsys,
        repo_config(org="org", namespace="code-x"),
        configured=[other],
        py_worker=False,
        wm=str(repos["c1"]),
        head=str(repos["c2"]),
    )
    done = _script(repos, **_replay(repos, ident))
    assert done.returncode != 0, done.stdout
    assert ("holds the checkout" if inside else "the checkout of org/code-y") in done.stderr
    assert _git(checkout, "rev-parse", "HEAD") == repos["c1"]
    assert (checkout / "a.py").read_text() == "edited\n"


def test_a_python_tier_beside_a_jvm_one_leaves_the_jvm_checkout_where_it_was(
    repos, monkeypatch, capsys
) -> None:
    """The entry names jvm and its tree has a root pom.xml and pyproject.toml, with the
    Python worker off. The JVM worker moves the entry's checkout without the entry lock,
    so the pass indexes Python's own checkout at git_head and the entry's stays at c1."""
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        org="org",
        namespace="code-x",
        git_dir=str(repos["bare"]),
        scip_checkout_dir=str(repos["checkout"]),
        scip_producer="jvm",
    )
    head = str(repos["c2"])
    tree = {TREE_KEY: f"{head}:{tree_scope(cfg)}:python,jvm"}
    ident = _real_ident(
        monkeypatch, capsys, cfg, py_worker=False, wm=str(repos["c1"]), head=head, extra=tree
    )
    done = _script(repos, **_replay(repos, ident))
    assert done.returncode == 0, done.stderr
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]
    own = Path(f"{repos['checkout']}.python")
    assert _git(own, "rev-parse", "HEAD") == repos["c2"]


@pytest.mark.parametrize("kind", ["clone", "earlier-build", "loom-made", "named"])
def test_a_clone_at_the_python_sibling_is_taken_only_when_the_entry_names_python(
    repos, monkeypatch, capsys, kind: str
) -> None:
    """The entry names jvm and its tree calls for python. A clone someone keeps at
    `<checkout>.python` stays as it is, and so does one this script made before it left the
    ref; one an earlier pass of the worker left is moved."""
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        org="org",
        namespace="code-x",
        git_dir=str(repos["bare"]),
        scip_checkout_dir=str(repos["checkout"]),
        scip_producer="jvm",
        scip_extra_producers=("python",) if kind == "named" else (),
    )
    own = Path(f"{repos['checkout']}.python")
    if kind == "loom-made":
        _worker_checkout(own, Path(str(repos["bare"])), str(repos["c1"]))
    elif kind == "earlier-build":
        own.mkdir()
        _git(own, "init", "-q")
        _git(own, "fetch", "-q", str(repos["bare"]), str(repos["c1"]))
        _git(own, "checkout", "-q", "--force", str(repos["c1"]))
    else:
        subprocess.run(["git", "clone", "-q", str(repos["bare"]), str(own)], check=True)
        _git(own, "checkout", "-q", str(repos["c1"]))
    (own / "a.py").write_text("edited\n")
    head = str(repos["c2"])
    tree = {TREE_KEY: f"{head}:{tree_scope(cfg)}:python,jvm"}
    ident = _real_ident(
        monkeypatch, capsys, cfg, py_worker=False, wm=str(repos["c1"]), head=head, extra=tree
    )
    done = _script(repos, **_replay(repos, ident))
    if kind in ("clone", "earlier-build"):
        assert done.returncode == 1, done.stdout
        assert "the python tier did not create" in done.stderr and "move it away" in done.stderr
        assert _git(own, "rev-parse", "HEAD") == repos["c1"]
        assert (own / "a.py").read_text() == "edited\n"
    else:
        assert done.returncode == 0, done.stderr
        assert _git(own, "rev-parse", "HEAD") == head


def test_the_checkout_the_script_makes_for_python_is_taken_by_the_next_pass(
    repos, monkeypatch, capsys
) -> None:
    """The first pass starts it empty and records that Loom moves it, as a worker's fetch
    does, so neither the next pass nor the Python worker takes it for someone's clone."""
    from server.code.app.index.compiler_tier import SCIP_HEAD_REF, resolve_checkout
    from server.code.app.index.producer_inference import TREE_KEY, tree_scope
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        org="org",
        namespace="code-x",
        git_dir=str(repos["bare"]),
        scip_checkout_dir=str(repos["checkout"]),
        scip_producer="jvm",
    )
    own = Path(f"{repos['checkout']}.python")
    for wm, head in ((str(repos["c1"]), str(repos["c2"])), (str(repos["c2"]), str(repos["c1"]))):
        tree = {TREE_KEY: f"{head}:{tree_scope(cfg)}:python,jvm"}
        ident = _real_ident(monkeypatch, capsys, cfg, py_worker=False, wm=wm, head=head, extra=tree)
        done = _script(repos, **_replay(repos, ident))
        assert done.returncode == 0, done.stderr
        assert _git(own, "rev-parse", "HEAD") == _git(own, "rev-parse", SCIP_HEAD_REF) == head
    assert resolve_checkout(cfg, "python")[2] is None


def test_an_identity_read_cut_short_stops_before_git(repos) -> None:
    """A read that ends before the last field names the first missing one and stops the
    pass, rather than reading the rest as empty."""
    done = _script(repos, **_replay(repos, "org\0code-x\0"))
    assert done.returncode == 1
    assert "the identity read ends before BASE" in done.stderr
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]
    assert not Path(str(repos["calls"])).exists()


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing-empty"])
@pytest.mark.parametrize("shared", [False, True], ids=["private", "shared"])
def test_python_s_own_checkout_gets_the_compiler_worker_s_mode(
    repos, monkeypatch, shared, existing
) -> None:
    """Under umask 022, Python's own checkout beside the entry's gets the mode the compiler
    worker gives a checkout before git writes into it: 0700, or 2770 when its group is
    `code_repos_shared_gid`. An existing empty directory gets it too. A directory the worker
    prepares beside it says which bits this filesystem keeps: macOS drops setgid for a group
    the user is not in."""
    from server.code.app.index.repo_modes import make_repo_dir
    from server.settings import settings

    tmp = Path(str(repos["tmp"]))
    own = Path(f"{repos['checkout']}.python")
    extra = {}
    if shared:
        os.chmod(tmp, 0o2775)  # the runbook's shared root: its group, setgid
        extra["LOOM_CODE_REPOS_SHARED_GID"] = str(tmp.stat().st_gid)
        monkeypatch.setattr(settings, "code_repos_shared_gid", tmp.stat().st_gid)
    want = 0o2770 if shared else 0o700
    control, probe = tmp / "control", tmp / "probe"
    make_repo_dir(str(control))
    probe.mkdir()
    probe.chmod(want)
    if existing:
        own.mkdir()
        own.chmod(0o755)
    done = _script(
        repos,
        **_ident(
            repos,
            "org",
            "code-x",
            str(repos["c1"]),
            str(repos["c2"]),
            str(repos["bare"]),
            "manual",
            str(own),
        ),
        **extra,
    )
    assert done.returncode == 0, done.stderr
    mode, kept = (stat.S_IMODE(d.stat().st_mode) for d in (own, probe))
    assert oct(mode) == oct(stat.S_IMODE(control.stat().st_mode))
    assert oct(mode) == oct(want if kept == want else want & 0o777)
    assert _git(own, "rev-parse", "HEAD") == repos["c2"]
