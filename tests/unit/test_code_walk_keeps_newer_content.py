"""A commit the walk reaches late keeps the files a newer commit already wrote.

The heal and the re-chunk write files at the head while the commit walk can be far behind
it, so a walked commit writes only the files no descendant of it wrote. The history here: B
adds f.py, g.py and h.py; C edits f.py and deletes g.py; D edits f.py again and adds g.py
back; E edits f.py and adds k.py; F edits f.py; U is an unrelated root commit.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import gitrepo, pass_commit
from server.code.app.index.ingest_pass import pass_outcome
from server.code.app.index.pass_budget import CodeIngestResult
from server.core.ch import sequential_reads_active
from server.settings import settings


def _history(tmp_path: Path) -> tuple[str, dict[str, str]]:
    work = tmp_path / "w"
    work.mkdir()

    def git(*a: str) -> str:
        return subprocess.run(
            ["git", "-C", str(work), "-c", "user.email=t@t", "-c", "user.name=t", *a],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(files: dict[str, str | None]) -> str:
        for rel, text in files.items():
            if text is None:
                (work / rel).unlink()
            else:
                (work / rel).parent.mkdir(parents=True, exist_ok=True)
                (work / rel).write_text(text)
        git("add", "-A")
        git("commit", "-qm", "c")
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    shas = {
        "B": commit({"f.py": "v = 0\n", "g.py": "g = 0\n", "h.py": "h = 0\n"}),
        "C": commit({"f.py": "v = 1\n", "g.py": None}),
        "D": commit({"f.py": "v = 2\n", "g.py": "g = 2\n"}),
        "E": commit({"f.py": "v = 3\n", "k.py": "k = 1\n"}),
        "F": commit({"f.py": "v = 4\n"}),
    }
    git("checkout", "-q", "--orphan", "other")
    shas["U"] = commit({"f.py": "u = 0\n"})
    return str(work / ".git"), shas


class _Index:
    """The live file rows, as the commit each was written at; the writers below are the only
    way a path's rows change, in every table."""

    def __init__(self, rows: dict[str, str]) -> None:
        self.rows = dict(rows)
        self.writes: list[tuple[str, str]] = []

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        # a heal's row from a moment ago may sit on another replica
        assert sequential_reads_active()
        return {p: {"indexed_commit": self.rows[p]} for p in paths if p in self.rows}

    async def ingest_file(self, repo: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        self.rows[path] = kw["commit_sha"]
        self.writes.append(("ingest", path))
        return SimpleNamespace(excluded="", skipped=True)

    async def tombstone_file(self, repo: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
        self.rows.pop(path, None)
        self.writes.append(("tombstone", path))
        return SimpleNamespace(caller_moves=[], call_sources=[])


class _Pace:
    """The pass clock: every round may start; records the files each round is timed by."""

    def __init__(self) -> None:
        self.timed: list[int] = []

    def can_start(self, files: int) -> bool:
        return True

    def observe(self, files: int, seconds: float) -> None:
        self.timed.append(files)


def _walk(
    index: _Index,
    git_dir: str,
    sha: str,
    entries: dict[str, str],
    result: CodeIngestResult | None = None,
    **kw: Any,
) -> tuple[CodeIngestResult, list[str]]:
    """The commit's files through the walk: the pass result and the changed paths it
    returns, which the risk refresh reads."""
    result = result if result is not None else CodeIngestResult()
    changed, *_ = asyncio.run(
        pass_commit._ingest_commit_files(
            index,
            "o",
            "code-ns",
            git_dir,
            sha,
            [SimpleNamespace(path=p, status=s) for p, s in entries.items()],
            embedder=SimpleNamespace(model_name="m"),
            llm=None,
            describe=False,
            embed_reuse_from="",
            denylist=None,
            result=result,
            gitrepo=gitrepo,
            ingest_file=index.ingest_file,
            tombstone_file=index.tombstone_file,
            **kw,
        )
    )
    return result, changed


@pytest.fixture(autouse=True)
def _per_file_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)


def test_a_commit_older_than_the_stored_rows_writes_nothing(tmp_path: Path) -> None:
    git_dir, c = _history(tmp_path)
    index = _Index({"f.py": c["D"], "g.py": c["D"]})
    result, changed = _walk(index, git_dir, c["C"], {"f.py": "M", "g.py": "D"})
    assert index.writes == []
    assert index.rows == {"f.py": c["D"], "g.py": c["D"]}
    # both count as done, and the risk refresh reads their live rows
    assert result.files_done == 2 and sorted(changed) == ["f.py", "g.py"]
    outcome = pass_outcome(result)
    assert (outcome["kept_newer_files"], outcome["kept_newer_deletes"]) == (1, 1)


def test_a_newer_commit_writes_over_an_older_one(tmp_path: Path) -> None:
    git_dir, c = _history(tmp_path)
    index = _Index({"f.py": c["C"]})
    result, _ = _walk(index, git_dir, c["D"], {"f.py": "M", "g.py": "A"})
    assert index.writes == [("ingest", "f.py"), ("ingest", "g.py")]
    assert index.rows == {"f.py": c["D"], "g.py": c["D"]}
    assert (result.kept_newer_files, result.kept_newer_deletes) == (0, 0)


@pytest.mark.parametrize(
    "stored",
    ["U", "C", "ab" * 20, None],
    ids=["unrelated", "same commit", "not in the mirror", "no row"],
)
def test_a_row_from_no_descendant_is_written(tmp_path: Path, stored: str | None) -> None:
    git_dir, c = _history(tmp_path)
    index = _Index({"f.py": c.get(stored, stored)} if stored else {})
    _walk(index, git_dir, c["C"], {"f.py": "M"})
    assert index.writes == [("ingest", "f.py")] and index.rows == {"f.py": c["C"]}


def test_a_walked_delete_leaves_a_path_a_newer_commit_added_back(tmp_path: Path) -> None:
    git_dir, c = _history(tmp_path)
    index = _Index({"g.py": c["D"]})
    _walk(index, git_dir, c["C"], {"g.py": "D"})
    assert index.writes == [] and index.rows == {"g.py": c["D"]}


def test_a_delete_over_an_older_row_and_the_re_add_after_it_both_land(tmp_path: Path) -> None:
    git_dir, c = _history(tmp_path)
    index = _Index({"g.py": c["B"]})
    _walk(index, git_dir, c["C"], {"g.py": "D"})
    assert index.rows == {}
    _walk(index, git_dir, c["D"], {"g.py": "A"})
    assert index.writes == [("tombstone", "g.py"), ("ingest", "g.py")]
    assert index.rows == {"g.py": c["D"]}


def test_each_stored_commit_is_asked_of_the_mirror_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir, c = _history(tmp_path)
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)  # a round per file
    asked: list[str] = []
    real = gitrepo.is_ancestor

    async def is_ancestor(git_dir: str, ancestor: str, descendant: str) -> bool | None:
        asked.append(descendant)
        return await real(git_dir, ancestor, descendant)

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    index = _Index({"f.py": c["D"], "g.py": c["D"], "h.py": c["B"]})
    _walk(index, git_dir, c["C"], {"f.py": "M", "g.py": "D", "h.py": "M"})
    assert sorted(asked) == sorted([c["D"], c["B"]])
    assert index.writes == [("ingest", "h.py")]


def test_a_round_it_keeps_whole_moves_the_cursor_and_is_timed_by_no_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept round takes a read and no write; timing it by its files would teach the pass
    clock a near-zero cost per file, and a round of real files could then start too late."""
    git_dir, c = _history(tmp_path)
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    saved: list[int] = []

    async def on_round(done: int) -> None:
        saved.append(done)

    index, pace = _Index({"f.py": c["D"], "g.py": c["D"], "h.py": c["B"]}), _Pace()
    entries = {"f.py": "M", "g.py": "D", "h.py": "M"}
    _walk(index, git_dir, c["C"], entries, on_round=on_round, clock=pace)
    assert saved == [1, 2] and pace.timed == [0, 0, 1]
    assert index.writes == [("ingest", "h.py")]


class _PackIndex(_Index):
    """The index as a commit's pack reads it too: each row's blob, from the mirror, and 21
    live symbols of each file, named after it, the last line first."""

    def __init__(self, rows: dict[str, str], git_dir: str) -> None:
        super().__init__(rows)
        self.git_dir = git_dir

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        rows = await super().file_rows_for_paths(org, ns, paths)
        for path, row in rows.items():
            name = f"{row['indexed_commit']}:{path}"
            blob = await asyncio.to_thread(
                subprocess.run,
                ["git", "--git-dir", self.git_dir, "rev-parse", name],
                check=True,
                capture_output=True,
                text=True,
            )
            row["blob_sha"] = blob.stdout.strip()
        return rows

    async def live_symbols_for_paths(self, org: str, ns: str, paths: list[str], tier: str) -> Any:
        assert tier == "treesitter" and sequential_reads_active()
        return {p: [_symbol(p, line) for line in range(21, 0, -1)] for p in paths}

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        pass


def _symbol(path: str, line: int) -> dict[str, Any]:
    """A live symbol row of `path` at `line`, as `live_symbols_for_paths` reads it."""
    name = f"{path.removesuffix('.py')}{line}"
    return {
        "qualified_name": name,
        "signature": "()",
        "symbol_id": f"{path}#{name}",
        "path": path,
        "kind": "function",
        "start_line": line,
        "end_line": line,
    }


def _pack(
    monkeypatch: pytest.MonkeyPatch,
    index: _PackIndex,
    git_dir: str,
    base: str,
    sha: str,
    *,
    skip: int = 0,
) -> tuple[int | None, list[dict[str, Any]]]:
    """`_ingest_commit` of `sha` under a subject naming a PR: what it returned, and the
    arguments of each pack it built."""
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)

    async def no_refresh(*a: Any) -> None:
        pass

    monkeypatch.setattr(pass_commit, "_refresh_unit_risk", no_refresh)
    packs: list[dict[str, Any]] = []

    async def build_pack(repo: Any, org: str, ns: str, **kw: Any) -> str:
        packs.append(kw)
        return "# pack"

    class _Git:
        def __getattr__(self, name: str) -> Any:
            return getattr(gitrepo, name)

        async def commit_subject(self, git_dir: str, sha: str) -> str:
            return "Edit f (#7)"

    landed = asyncio.run(
        pass_commit._ingest_commit(
            index,
            "o",
            "code-ns",
            git_dir,
            base,
            sha,
            embedder=SimpleNamespace(model_name="m"),
            llm=None,
            describe=False,
            prefixes=("",),
            result=CodeIngestResult(),
            build_pack=build_pack,
            estimate_tokens=len,
            build_row=lambda table, **kw: kw,
            gitrepo=_Git(),
            ingest_file=index.ingest_file,
            tombstone_file=index.tombstone_file,
            skip=skip,
        )
    )
    return landed, packs


def test_a_round_that_fails_counts_none_of_its_kept_files(tmp_path: Path) -> None:
    """A kept file is counted once its round lands: a round that fails lands nothing, and
    the next pass walks it again."""
    git_dir, c = _history(tmp_path)

    class _Failing(_Index):
        async def ingest_file(self, repo: Any, org: str, ns: str, *, path: str, **kw: Any) -> Any:
            raise RuntimeError("insert failed")

    index, result = _Failing({"f.py": c["D"], "h.py": c["B"]}), CodeIngestResult()
    with pytest.raises(RuntimeError, match="insert failed"):
        _walk(index, git_dir, c["C"], {"f.py": "M", "h.py": "M"}, result=result)
    assert (result.kept_newer_files, result.kept_newer_deletes) == (0, 0)


@pytest.mark.parametrize(
    ("stored", "skip", "round_files", "writes"),
    [
        ({"f.py": "D"}, 0, 0, [("tombstone", "g.py")]),
        ({"f.py": "D", "g.py": "D"}, 0, 0, []),
        ({"f.py": "D", "g.py": "D"}, 0, 1, []),
        ({}, 1, 0, [("tombstone", "g.py")]),
    ],
    ids=[
        "a kept file",
        "a kept file and a kept delete",
        "a kept file and a kept delete, a round each",
        "an earlier pass",
    ],
)
def test_the_pack_of_a_commit_counts_the_files_whose_symbols_it_lacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored: dict[str, str],
    skip: int,
    round_files: int,
    writes: list[tuple[str, str]],
) -> None:
    """The pack lists the symbols of the files this pass wrote. A kept file's rows are a
    later commit's, and an earlier pass wrote the first `skip` files, so the pack is told
    how many files it lists no symbols of; a delete has none to list."""
    git_dir, c = _history(tmp_path)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    index = _PackIndex({path: c[commit] for path, commit in stored.items()}, git_dir)
    landed, packs = _pack(monkeypatch, index, git_dir, c["B"], c["C"], skip=skip)
    assert landed is None and index.writes == writes
    assert [(p["changed_paths"], p["unlisted_files"]) for p in packs] == [(["f.py", "g.py"], 1)]
    assert [p["after_ingest"] for p in packs] == [True]  # the pass has just written the index


@pytest.mark.parametrize(
    "fails", ["", "blob_ids_at", "live_symbols_for_paths"], ids=["read", "git", "symbols"]
)
def test_a_kept_file_no_later_commit_changed_has_its_live_symbols_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """A heal at F wrote both files E changed. `k.py` is as E left it, so E's pack lists its
    live symbols as it does a written file's, the first 20 in source order; `f.py`, which F
    changed, is counted as not listed. When the blob or the symbol read fails, the pack is
    built with both counted."""
    git_dir, c = _history(tmp_path)
    index = _PackIndex({"f.py": c["F"], "k.py": c["F"]}, git_dir)

    async def unreadable(*a: Any) -> Any:
        raise TimeoutError(f"{fails} timed out")

    if fails:
        monkeypatch.setattr(gitrepo if fails == "blob_ids_at" else index, fails, unreadable)
    landed, packs = _pack(monkeypatch, index, git_dir, c["D"], c["E"])
    assert landed is None and index.writes == []
    (pack,) = packs
    assert pack["changed_paths"] == ["f.py", "k.py"]
    first_20 = [
        {k: v for k, v in _symbol("k.py", line).items() if k not in ("start_line", "end_line")}
        for line in range(1, 21)
    ]
    assert (pack["changed_symbols"], pack["unlisted_files"]) == (
        ([], 2) if fails else (first_20, 1)
    )


@pytest.mark.parametrize(
    ("unlisted", "said"),
    [
        (0, ""),
        (1, " · symbols of 1 file not listed"),
        (2, " · symbols of 2 files not listed"),
    ],
)
def test_a_pack_header_says_how_many_files_it_lists_no_symbols_of(unlisted: int, said: str) -> None:
    from server.code.app.index.packs import build_pr_pack
    from server.code.store.index import CodeRepo

    class _NoRows:
        async def query_all(self, *a: Any, **k: Any) -> list[Any]:
            return []

    pack = asyncio.run(
        build_pr_pack(
            CodeRepo(_NoRows()),  # type: ignore[arg-type]
            "o",
            "ns",
            pr_number=7,
            title="t",
            commit_sha="c" * 40,
            changed_paths=["f.py", "g.py"],
            changed_symbols=[],
            unlisted_files=unlisted,
        )
    )
    header = f"merge commit: {'c' * 12} · files changed: 2 · symbols touched: 0"
    assert pack.splitlines()[1] == header + said


def test_a_mixed_round_reads_ahead_and_is_timed_by_the_files_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With batched reads on, a round that keeps some of its files prefetches the rows and
    the models of the others alone, and the pass clock times it by them."""
    from server.code.app.index.round_reads import RoundReads

    git_dir, c = _history(tmp_path)
    monkeypatch.setattr(settings, "code_ingest_round_files", 3)  # one round of all three
    prefetched: list[list[str]] = []
    modelled: list[list[str]] = []

    async def prefetch(self: Any, sources: dict[str, bytes], denylist: Any = None) -> None:
        prefetched.append(sorted(sources))

    async def models(reads: Any, org: str, ns: str, sources: dict[str, bytes], **kw: Any) -> None:
        modelled.append(sorted(sources))

    monkeypatch.setattr(RoundReads, "prefetch", prefetch)
    monkeypatch.setattr(pass_commit, "_prefetch_round_models", models)
    index, pace = _Index({"f.py": c["D"], "g.py": c["D"], "h.py": c["B"]}), _Pace()
    _walk(index, git_dir, c["C"], {"f.py": "M", "g.py": "D", "h.py": "M"}, clock=pace)
    assert prefetched == modelled == [["h.py"]] and pace.timed == [1]
    assert index.writes == [("ingest", "h.py")]
