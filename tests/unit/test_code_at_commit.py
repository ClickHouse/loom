# ruff: noqa: F811 — the `intel` fixture is imported from test_code_test_gate and named in signatures
"""`at` on code.test_gate and code.tests_for: the head's rows, less the test files an
older commit does not hold, checked on a real mirror in one batch."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.app import at_commit
from server.code.app.index import gitrepo
from server.code.app.symbol.test_links import Links
from server.core.errors import ValidationError
from tests.unit import test_code_tests_for as facets
from tests.unit.test_code_test_gate import _DIFF, _gate, _Repo, intel  # noqa: F401 — fixture reuse

GTEST = "src/tests/gtest_parts.cpp"  # the test a later fix added
MAPPED = "tests/queries/0_stateless/01234_a.sql"  # there at the commit, changed after it
STEADY = "tests/queries/0_stateless/01111_b.sql"  # the same at both


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _no_user_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A repository whose second commit adds GTEST and edits MAPPED, plus a side commit
    the head does not contain, served as the namespace's mirror."""
    wt = tmp_path / "w"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    for path, text in {"src/A.cpp": "f\n", MAPPED: "SELECT 1;\n", STEADY: "SELECT 2;\n"}.items():
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text(text)
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / GTEST).parent.mkdir(parents=True)
    (wt / GTEST).write_text("TEST(Parts, x) {}\n")
    (wt / MAPPED).write_text("SELECT 1;\nSELECT 3;\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a later fix and its test")
    head = _git(wt, "rev-parse", "HEAD")
    _git(wt, "checkout", "-q", "-b", "side", old)
    (wt / "side.txt").write_text("x\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "off the branch")
    side = _git(wt, "rev-parse", "HEAD")
    git_dir = str(wt / ".git")

    async def served(cfg: Any, *, op: str = "", head: str = "") -> tuple[str, str]:
        return git_dir, ""

    monkeypatch.setattr(at_commit, "history_dir", served)
    monkeypatch.setattr(at_commit, "repo_for_namespace", lambda org, ns: object())
    return {"git_dir": git_dir, "old": old, "head": head, "side": side}


class _State:
    def __init__(self, head: str) -> None:
        self.head = head

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.head if key == "git_head" else ""


# ---- the batch read ---------------------------------------------------------------


async def test_one_batch_names_each_revisions_blobs(mirror) -> None:
    git_dir, old, head = mirror["git_dir"], mirror["old"], mirror["head"]
    asked = {GTEST, MAPPED, STEADY, "src/tests", "nowhere.sql", "two\nlines.sql"}
    ids = await gitrepo.blob_ids_at(git_dir, (old, head), asked)
    # a directory, a missing path and a name the batch input cannot carry hold no blob
    assert set(ids[old]) == {MAPPED, STEADY}
    assert set(ids[head]) == {GTEST, MAPPED, STEADY}
    assert (
        ids[old][STEADY] == ids[head][STEADY] == _git(Path(git_dir), "rev-parse", f"{old}:{STEADY}")
    )
    assert ids[old][MAPPED] != ids[head][MAPPED]
    assert await gitrepo.blob_paths_at(git_dir, old, asked) == {MAPPED, STEADY}


# ---- resolving the commit -----------------------------------------------------------


async def test_a_commit_inside_the_head_resolves_and_an_abbreviation_is_expanded(mirror) -> None:
    repo = _State(mirror["head"])
    assert await at_commit.resolve(repo, "o", "n", "", op="code.test_gate") is None
    at = await at_commit.resolve(repo, "o", "n", mirror["old"][:10].upper(), op="code.test_gate")
    assert at == at_commit.AtCommit(mirror["old"], mirror["head"], mirror["git_dir"])
    assert at.past
    at = await at_commit.resolve(repo, "o", "n", mirror["head"], op="code.test_gate")
    assert at is not None and not at.past


@pytest.mark.parametrize("which", ["side", "later", "unknown"])
async def test_a_commit_outside_the_indexed_head_is_refused(mirror, which) -> None:
    # off the branch; after the indexed head; not in the mirror at all
    head = mirror["old"] if which == "later" else mirror["head"]
    sha = {"side": mirror["side"], "later": mirror["head"], "unknown": "d" * 40}[which]
    with pytest.raises(ValidationError, match="not a commit the indexed head contains"):
        await at_commit.resolve(_State(head), "o", "n", sha, op="code.tests_for")


async def test_no_mirror_on_this_host_is_refused_with_why(monkeypatch) -> None:
    async def absent(cfg: Any, *, op: str = "", head: str = "") -> tuple[str, str]:
        return "", "no_git_mirror: cloning acme/repo"

    monkeypatch.setattr(at_commit, "history_dir", absent)
    monkeypatch.setattr(at_commit, "repo_for_namespace", lambda org, ns: object())
    with pytest.raises(ValidationError, match="no_git_mirror: cloning acme/repo"):
        await at_commit.resolve(_State("a" * 40), "o", "n", "abc1234", op="code.test_gate")


# ---- code.test_gate ----------------------------------------------------------------


class _GateRepo(_Repo):
    def __init__(self, head: str) -> None:
        super().__init__()
        self.head = head

    async def get_state(self, org, ns, key):
        return self.head if key == "git_head" else "c" * 40


async def test_the_gate_at_the_merge_leaves_out_the_test_a_later_fix_added(intel, mirror) -> None:
    repo = _GateRepo(mirror["head"])
    now = await _gate(intel, repo, diff=_DIFF)
    assert [t["test_path"] for t in now.tests] == [GTEST, MAPPED]
    assert now.unlinked == [] and now.at == {}

    out = await _gate(intel, repo, diff=_DIFF, at=mirror["old"])
    # the static_call row's file came after the commit; the map row's file was there
    assert [(t["test_path"], t["why"]) for t in out.tests] == [(MAPPED, "test_map")]
    assert out.tests[0]["changed_since_at"] is True
    # with the chain's test gone, no test is linked to f
    assert [u["qualified_name"] for u in out.unlinked] == ["DB::A::f"]
    assert out.at == {"sha": mirror["old"], "head": mirror["head"], "dropped": 1}
    assert out.epistemic == "lower_bound" and "head_links" in out.causes


async def test_the_gate_at_the_head_is_the_gate_without_at(intel, mirror) -> None:
    repo = _GateRepo(mirror["head"])
    now = await _gate(intel, repo, diff=_DIFF)
    out = await _gate(intel, repo, diff=_DIFF, at=mirror["head"])
    assert out.tests == now.tests and out.unlinked == now.unlinked
    assert out.causes == now.causes and "head_links" not in out.causes
    assert out.at == {"sha": mirror["head"], "head": mirror["head"], "dropped": 0}


async def test_a_coverage_run_the_commit_does_not_contain_is_left_out(mirror) -> None:
    old, head = mirror["old"], mirror["head"]
    at = at_commit.AtCommit(old, head, mirror["git_dir"])
    links = Links(
        measured={
            "s1": {"executed": True, "commit": old, "body": []},
            "s2": {"executed": True, "commit": head, "body": []},
            "s3": {"executed": False, "commit": head, "body": []},
        },
        coverage=[
            {"test_path": MAPPED, "roots": ["s1", "s2"], "confidence": 0.5},
            {"test_path": STEADY, "roots": ["s2"], "confidence": 0.5},
            {"test_path": GTEST, "roots": ["s1"], "confidence": 0.5},
        ],
        neighbors=[{"path": GTEST, "callees": 2}, {"path": STEADY, "callees": 1}],
        named={GTEST: "src/parts.py"},
    )
    got = await at_commit.gate_inputs(
        at, links, [{"test_path": GTEST}], ["src/A.cpp", GTEST], op="code.test_gate"
    )
    # only the run at a commit the merge contains measured anything
    assert got.links.measured == {"s1": links.measured["s1"]}
    assert got.links.coverage == [{"test_path": MAPPED, "roots": ["s1"], "confidence": 0.5}]
    assert got.links.neighbors == [{"path": STEADY, "callees": 1}]
    assert got.links.named == {} and got.test_map == [] and got.paths == ["src/A.cpp"]
    assert got.seen.dropped == 1 and got.seen.changed == {MAPPED}


# ---- code.tests_for ----------------------------------------------------------------


class _FacetRepo(facets._Repo):
    def __init__(self, rows: list[dict[str, Any]], total: int, head: str) -> None:
        super().__init__(rows, total)
        self.head = head

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.head if key == "git_head" else ""


def _row(path: str) -> dict[str, Any]:
    return {"path": path, "ordinals": [1], "lines": [1], "confidence": 1.0, "same_statement": True}


async def test_tests_for_at_the_merge_reads_wide_and_leaves_out_later_files(
    monkeypatch, mirror
) -> None:
    from server.code.app import coverage as cc

    rows = [_row(GTEST), _row(MAPPED), _row(STEADY)]
    repo = _FacetRepo(rows, total=3, head=mirror["head"])
    facets._patch(monkeypatch, repo)

    class _In(facets._Input):
        at = mirror["old"]

    out = await cc.handle_code_tests_for(_In())
    assert [t["path"] for t in out.tests] == [MAPPED, STEADY]
    assert out.tests[0]["changed_since_at"] is True and "changed_since_at" not in out.tests[1]
    assert out.total == 2 and out.truncated is False
    assert out.at == {"sha": mirror["old"], "head": mirror["head"], "dropped": 1}
    # past the commit the read is the op's widest, cut to `limit` after the check
    assert repo.calls[0][3] == 500

    out = await cc.handle_code_tests_for(facets._Input())
    assert [t["path"] for t in out.tests] == [GTEST, MAPPED] and out.at == {}
    assert repo.calls[1][3] == 2
