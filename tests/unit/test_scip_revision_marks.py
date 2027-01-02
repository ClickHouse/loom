"""A compiler build vouches for the bytes of the commit it built. A fast-tier row of a
file indexed at a commit the build's commit does not contain, holding other bytes than the
file's there, reads stale against that build (`scip_delta._untied`): a row a fast
tier wrote from a later commit, on a host whose mirror is ahead or before a late batch of
an older commit applied."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import gitrepo, scip_delta
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.revision_marks

MISSING = "f" * 40


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def history(tmp_path: Path) -> dict[str, Any]:
    """`main` changes `a.go` at each commit: `base`, then `a` (the build's), then `b`;
    `b.go` keeps its bytes after `base`. `side` branches off `base` and changes `a.go`."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    commits: dict[str, str] = {}
    for name, text in (("base", "0"), ("a", "1"), ("b", "2")):
        (root / "a.go").write_text(f"package a // {text}\n")
        (root / "b.go").write_text("package b\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", name)
        commits[name] = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "-b", "side", commits["base"])
    (root / "a.go").write_text("package a // side\n")
    _git(root, "commit", "-qam", "side")
    commits["side"] = _git(root, "rev-parse", "HEAD")
    blobs = {
        (name, path): _git(root, "rev-parse", f"{sha}:{path}")
        for name, sha in commits.items()
        for path in ("a.go", "b.go")
    }
    return {"git_dir": str(root / ".git"), "commits": commits, "blobs": blobs}


@pytest.fixture
def entry(monkeypatch: pytest.MonkeyPatch, history: dict[str, Any]) -> None:
    cfg = repo_config(org="o", namespace="n", git_dir=history["git_dir"])
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: cfg if (org, ns) == ("o", "n") else None,
    )


class _Marks:
    """The marks and fast-tier rows `end_tied_marks` reads, for one namespace."""

    def __init__(self, marks: dict[str, str], rows: dict[str, tuple[str, str]]) -> None:
        self.marks = marks  # path -> value, under the Go tier
        self.rows = rows
        self.writes: list[dict[str, str]] = []
        self.reads: list[list[str]] = []

    async def scip_revision_marks(self, org: str, ns: str, tier: str) -> dict[str, str]:
        assert tier == "go"
        return {
            p: v.removeprefix("revision:")
            for p, v in self.marks.items()
            if v.startswith("revision:")
        }

    async def file_revisions(
        self, org: str, ns: str, paths: list[str], *, held_to: datetime | None = None
    ) -> dict[str, tuple[str, str]]:
        self.reads.append(paths)
        return {p: self.rows[p] for p in paths if p in self.rows}

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.writes.append(rows)


@pytest.mark.asyncio
async def test_the_commits_a_tip_does_not_contain_are_its_descendants_other_lines_and_unknowns(
    history: dict[str, Any],
) -> None:
    c = history["commits"]
    asked = [c["base"], c["a"], c["b"], c["side"], MISSING, "", "not-a-sha"]
    assert await gitrepo.not_contained(history["git_dir"], asked, c["a"]) == {
        c["b"],
        c["side"],
        MISSING,
    }
    assert await gitrepo.not_contained(history["git_dir"], [c["base"]], c["a"]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "indexed", "bytes_of", "stale"),
    [
        ("a.go", "b", "b", True),  # a later commit's bytes
        ("a.go", "side", "side", True),  # another line's
        ("a.go", "missing", "b", True),  # a commit this mirror does not hold, other bytes
        ("a.go", "b", "", True),  # a later commit's row with no blob
        ("b.go", "b", "b", False),  # a later commit, the build's bytes
        ("a.go", "missing", "a", False),  # an unknown commit, the build's bytes
        ("a.go", "a", "a", False),  # the build's commit
        ("a.go", "base", "base", False),  # an ancestor's: the fast tier behind the build
        ("a.go", "", "b", False),  # no commit: a row older than the column
    ],
)
async def test_a_row_reads_stale_against_a_build_only_past_its_commit_and_with_other_bytes(
    history: dict[str, Any], entry: None, path: str, indexed: str, bytes_of: str, stale: bool
) -> None:
    c, blobs = history["commits"], history["blobs"]
    commit = MISSING if indexed == "missing" else c.get(indexed, "")
    blob = blobs[(bytes_of, path)] if bytes_of else ""
    revisions = {path: (commit, blob)}
    got = await scip_delta._untied(history["git_dir"], c["a"], revisions)
    assert got == ({path} if stale else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["no entry", "no mirror", "commit not held", "read fails"])
async def test_a_mirror_that_cannot_say_marks_each_row_of_another_commit(
    history: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str
) -> None:
    """An entry nothing mirrors leaves the rows to their age. Where the entry is mirrored
    but the read of the build's commit fails, or this host lacks the mirror or the commit,
    nothing ties a row to the build: a native pass's check and an uploaded batch's mark each
    row indexed at another commit, and leave one at the build's."""
    c, blobs = history["commits"], history["blobs"]
    git_dir = str(tmp_path / "absent.git") if cause == "no mirror" else history["git_dir"]
    cfg = None if cause == "no entry" else repo_config(org="o", namespace="n", git_dir=git_dir)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)
    build = MISSING if cause == "commit not held" else c["a"]
    if cause == "read fails":

        async def raises(*_: Any) -> set[str]:
            raise OSError("the ancestry read failed")

        monkeypatch.setattr(gitrepo, "not_contained", raises)
    else:
        # no host can read an entry nothing mirrors; a mirrored one this host cannot read
        want = None if cause == "no entry" else ""
        assert await scip_delta._mirror_for("o", "n", build) == want
    rows = {"a.go": (c["b"], blobs[("b", "a.go")]), "b.go": (build, blobs[("a", "b.go")])}
    repo = _Marks({}, rows)
    got = await scip_delta.uncovered_of(repo, "o", "n", build, ["a.go", "b.go"])  # type: ignore[arg-type]
    assert got == (set() if cause == "no entry" else {"a.go"})
    if cause == "no entry":
        assert repo.reads == []  # no row read that could mark nothing


@pytest.mark.asyncio
@pytest.mark.parametrize(("tier", "marks"), [("clang", True), ("jvm", False)])
async def test_a_tier_dated_by_indexed_at_ties_no_row_it_applies(
    history: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str, marks: bool
) -> None:
    """On a host without the entry's mirror, a C++ apply marks a file it applied whose
    row, no newer than the watermark, is indexed at another commit. A JVM apply marks
    none: its watermark's time is when the fast tier reached the build's commit, so a row
    written before it holds that commit's bytes (`INDEXED_AT_TIERS`)."""
    c, blobs = history["commits"], history["blobs"]
    cfg = repo_config(org="o", namespace="n", git_dir=str(tmp_path / "absent.git"))
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)

    class _Applied(_Marks):
        async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any]:
            return {"value": c["base"], "updated_at": datetime(2026, 1, 1)}

    repo = _Applied({}, {"A.java": (c["base"], blobs[("base", "a.go")])})
    applied = {"A.java"}
    await scip_delta._mark_stale(
        repo, "o", "n", tier, c["a"], set(), applied, set(), applied, restored=set(), late=False
    )
    assert repo.writes == ([{f"scip_stale:{tier}:A.java": f"revision:{c['a']}"}] if marks else [])


@pytest.mark.asyncio
async def test_a_failed_mirror_read_ties_no_row(history: dict[str, Any]) -> None:
    c, blobs = history["commits"], history["blobs"]
    revisions = {"a.go": (c["b"], blobs[("b", "a.go")])}
    assert await scip_delta._untied(history["git_dir"] + "-gone", c["a"], revisions) is None


@pytest.mark.asyncio
async def test_a_mark_ends_once_the_row_holds_the_bytes_of_the_build_it_stood_against(
    history: dict[str, Any], entry: None
) -> None:
    """`a.go`'s row, at `b` here, holds the bytes of `base`, the commit its mark stood
    against (the change was reverted): the compiler rows of `base` describe it, so its mark
    ends. `b.go`'s mark names a commit the mirror lacks, so it stays, and a mark of a
    skipped document is no row's to end. Then a row that holds other bytes than its mark's
    commit keeps its mark."""
    c, blobs = history["commits"], history["blobs"]
    marks = {
        "a.go": f"revision:{c['base']}",
        "b.go": f"revision:{MISSING}",
        "c.go": c["a"],  # a skipped document's
    }
    rows = {
        "a.go": (c["b"], blobs[("base", "a.go")]),
        "b.go": (c["b"], blobs[("b", "b.go")]),
        "c.go": (c["b"], ""),
    }
    repo = _Marks(marks, rows)
    await scip_delta.end_tied_marks(repo, "o", "n", "go")  # type: ignore[arg-type]
    assert repo.writes == [{"scip_stale:go:a.go": ""}]
    repo = _Marks({"a.go": f"revision:{c['a']}"}, {"a.go": (c["b"], blobs[("b", "a.go")])})
    await scip_delta.end_tied_marks(repo, "o", "n", "go")  # type: ignore[arg-type]
    assert repo.writes == []
