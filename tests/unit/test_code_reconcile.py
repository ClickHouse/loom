"""Content-based reconciliation: stale = chunk commit older than the file's
last change at head; one diff per distinct commit; heal is bounded and never
touches the watermark; the gauge reads the state row the worker writes."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.code.app.index.gitrepo import DiffEntry
from server.code.app.index.reconcile import HealResult, find_stale_paths, heal
from server.code.store.index.repair_evidence import RetiredRow, capture_written_rows
from tests.unit.claims_fake import held_leases
from tests.unit.code_fixtures import repo_config


class _Repo:
    def __init__(self, rows):
        self.rows = rows
        self.state: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.repair_done: set[RetiredRow] = set()
        self.refused: dict[str, str] = {}
        self.retired: dict[str, str] = {}

    async def file_identities(self, org, ns):
        return [(p, c, "") for p, c in self.rows]

    async def all_state(self, org, ns):
        return self.state

    async def set_state(self, org, ns, key, value, detail=""):
        self.state[key] = {"value": value, "detail": detail}

    rewrite_state = set_state

    async def set_repair_done(self, org, ns, head, evidence):
        self.repair_done.update(evidence)

    async def insert_rows(self, table, rows):
        capture_written_rows(table, rows)

    async def ingest_refusals(self, org, ns):
        return dict(self.refused)

    async def record_ingest_refusals(self, org, ns, refused):
        self.refused.update(refused)

    async def retire_ingest_refusals(self, org, ns, retired):
        for path in retired:
            del self.refused[path]
        self.retired.update(retired)

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        return {p: [] for p in paths}


HEAD = "h" * 40


def _diff_factory(changed_by_commit: dict[str, set[str]], calls: list[str]):
    async def diff_files(git_dir, base, head):
        calls.append(base)
        if base == "gone":
            raise RuntimeError("bad object")
        return [DiffEntry(status="M", path=p) for p in changed_by_commit.get(base, set())]

    return diff_files


def test_find_stale_paths_one_diff_per_commit_and_floor_on_truncation():
    rows = [
        ("src/a.cpp", "c1"),
        ("src/b.cpp", "c1"),
        ("src/c.cpp", "c1"),  # biggest group
        ("src/d.cpp", "c2"),
        ("src/e.cpp", "c2"),
        ("src/f.cpp", HEAD),  # already at head: never diffed
        ("src/g.cpp", "gone"),  # commit unknown to the clone
    ]
    calls: list[str] = []
    diff = _diff_factory(
        {"c1": {"src/a.cpp", "src/zzz_not_indexed.cpp"}, "c2": {"src/e.cpp"}}, calls
    )
    repo = _Repo(rows)
    res = asyncio.run(find_stale_paths(repo, "/git", "o", "n", HEAD, diff_files=diff))
    assert res.stale == ["src/a.cpp", "src/e.cpp"], "changed since its chunk commit, and indexed"
    assert sorted(calls) == ["c1", "c2", "gone"], "one diff per distinct commit, head skipped"
    assert res.commits_distinct == 3 and res.commits_checked == 2 and res.commits_failed == 1
    assert res.paths_total == 7 and not res.truncated

    calls.clear()
    res2 = asyncio.run(
        find_stale_paths(repo, "/git", "o", "n", HEAD, diff_files=diff, max_commits=1)
    )
    assert res2.truncated and calls == ["c1"], "largest group first when capped"
    assert res2.stale == ["src/a.cpp"], "a floor, flagged as such"


def test_heal_reingests_only_listed_paths_and_counts_moves():
    class _Emb:
        model_name = "text-embedding-3-small"

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")

    seen: list[str] = []

    async def show_file(git_dir, sha, path, max_bytes=0):
        return None if path == "src/deleted.cpp" else b"int x;"

    class _Stats:
        chunks_new, chunks_moved, symbols_moved = 0, 3, 2

    async def ingest_file(repo, org, ns, *, path, source, commit_sha, **kw):
        seen.append(path)
        assert commit_sha == HEAD and kw["embedding_model"] == "text-embedding-3-small"
        if path == "src/boom.cpp":
            raise ValueError("parse")
        return _Stats()

    res = asyncio.run(
        heal(
            _Repo([]),
            _Cfg(),
            HEAD,
            ["src/a.cpp", "src/deleted.cpp", "src/boom.cpp"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
        )
    )
    assert sorted(seen) == ["src/a.cpp", "src/boom.cpp"], (
        "missing file skipped without an ingest call"
    )
    assert (res.files, res.chunks_moved, res.symbols_moved, res.errors) == (1, 3, 2, 1)
    assert [type(s) for s in res.file_stats] == [_Stats], "kept for the dependents step"


@pytest.mark.asyncio
async def test_worker_reconcile_is_interval_gated_and_writes_the_state_row(monkeypatch):
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 3600)
    # the reconcile's dependents step (default on) has its own tests in
    # test_code_ingest_dependents.py; this one is about the interval gate
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    repo = _Repo([])
    result = ingest_budget.CodeIngestResult()

    class _Found:
        stale = ["src/a.cpp", "src/b.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 2, 10, 3, 3
        commits_failed, truncated, took_ms = 0, False, 12
        retired: dict[str, str] = {}
        missing: dict[str, str] = {}

    async def find(*a, **k):
        return _Found()

    async def do_heal(*a, **k):
        return HealResult(files=2, chunks_moved=5, symbols_moved=4, attempted=2)

    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.embedding.embedder.get_embedder", new=lambda: object()),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, result)
        assert result.reconciled == 2 and result.healed == 2
        row = repo.state["reconcile"]
        assert row["value"] == "0", "value = stale paths remaining after the heal"
        detail = json.loads(row["detail"])
        assert detail["stale"] == 2 and detail["healed"] == 2 and detail["chunks_moved"] == 5
        assert detail["head"] == HEAD[:12] and detail["at"] > 0

        # second call inside the interval: gated, nothing rewritten
        repo.state["reconcile"]["value"] = "sentinel"
        await w._maybe_reconcile(repo, _Cfg(), HEAD, ingest_budget.CodeIngestResult())
        assert repo.state["reconcile"]["value"] == "sentinel"


def test_heal_passes_the_scope_and_the_live_hash_through_and_counts_identical_files():
    """A scoped heal hands ingest_file the stages that moved and
    the recorded content hash of each path; an unscoped heal passes neither
    (a content repair runs every stage, and older fakes need not know)."""

    class _Emb:
        model_name = "m"

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")

    calls: list[dict[str, Any]] = []

    async def show_file(git_dir, sha, path, max_bytes=0):
        return b"int x;"

    class _Stats:
        chunks_new, chunks_moved, symbols_moved = 0, 0, 0

        def __init__(self, path):
            self.identical = path == "src/same.cpp"
            self.stages_run = ("chunk",)

    async def ingest_file(repo, org, ns, *, path, source, commit_sha, **kw):
        calls.append({"path": path, **kw})
        return _Stats(path)

    res = asyncio.run(
        heal(
            _Repo([]),
            _Cfg(),
            HEAD,
            ["src/same.cpp", "src/diff.cpp"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
            stages=frozenset({"chunk"}),
            live_hashes={"src/same.cpp": "abc"},
        )
    )
    by_path = {c["path"]: c for c in calls}
    assert (
        by_path["src/same.cpp"]["stages"] == {"chunk"}
        and by_path["src/same.cpp"]["live_content_hash"] == "abc"
    )
    assert by_path["src/diff.cpp"]["live_content_hash"] == "", (
        "unknown hash: ingest_file will run every stage"
    )
    assert (res.files, res.scoped, res.identical) == (2, 2, 1)

    calls.clear()
    res = asyncio.run(
        heal(
            _Repo([]),
            _Cfg(),
            HEAD,
            ["src/a.cpp"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
        )
    )
    assert "stages" not in calls[0] and "live_content_hash" not in calls[0]
    assert (res.scoped, res.identical) == (0, 0)


class _Generations(_Repo):
    """A repo whose state generation moves on each state write, as the store's does."""

    def __init__(self) -> None:
        super().__init__([])
        self.writes: list[str] = []

    async def set_state(self, org, ns, key, value, detail=""):
        self.writes.append(key)
        await super().set_state(org, ns, key, value, detail)

    async def state_generation(self, org, ns):
        return len(self.writes)


class _Emb:
    model_name = "text-embedding-3-small"


class _Moved:
    chunks_new, chunks_moved, symbols_moved = 0, 1, 1


def _heal_cfg(*_a: Any, **_k: Any) -> Any:
    return repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")


def test_a_cli_heal_moves_the_state_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """`loom code reconcile --heal` rewrites names at the branch head and moves no
    watermark; the heal's `name_table` row moves the generation a server keys its
    name answers on."""
    import argparse

    from server.cli import code_maintenance
    from server.code.app.index import gitrepo, ingest, reconcile
    from server.code.store import index as code_index

    repo = _Generations()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def head_sha(*_a: Any) -> str:
        return HEAD

    async def show_file(git_dir, sha, path, max_bytes=0):
        return b"int x;"

    async def ingest_file(*_a: Any, **_k: Any) -> Any:
        return _Moved()

    class _Found:
        stale = ["src/a.cpp", "src/b.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 2, 2, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1

    async def find(*_a: Any, **_k: Any) -> Any:
        return _Found()

    monkeypatch.setattr(code_maintenance, "_repo_cfg", _heal_cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", nothing)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    held_leases(monkeypatch)  # the heal holds the entry's refresh lease
    monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(gitrepo, "head_sha", head_sha)
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(reconcile, "find_stale_paths", find)
    # The CLI may also re-resolve the heal's dependents; that step has its own tests.
    monkeypatch.setattr(reconcile, "resolve_heal_dependents", nothing, raising=False)
    monkeypatch.setattr("server.code.app.index.denylist.load_denylist", nothing)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Emb)
    args = argparse.Namespace(heal=True, no_fetch=True, max_commits=10, show=0, limit=0)

    before = asyncio.run(repo.state_generation("o", "n"))
    assert asyncio.run(code_maintenance._reconcile(args)) == 0
    assert asyncio.run(repo.state_generation("o", "n")) > before
    # The dependents step's own rows (its queue) are its tests' to pin.
    writes = [k for k in repo.writes if not k.startswith("dependents_")]
    assert writes == ["name_table"], "no watermark moves: a repair proves nothing else"
    assert not repo.repair_done
    row = repo.state["name_table"]
    detail = json.loads(row["detail"])
    assert row["value"] == HEAD and (detail["by"], detail["files"]) == ("heal", 2)


def test_a_heal_that_raises_after_a_write_still_moves_the_generation() -> None:
    """The first round writes; the second raises. The caller sees the heal's own
    exception, and the rows already written are recorded."""
    repo = _Generations()

    async def show_file(git_dir, sha, path, max_bytes=0):
        if path == "src/b.cpp":
            raise RuntimeError("mirror gone")
        return b"int x;"

    async def ingest_file(*_a: Any, **_k: Any) -> Any:
        return _Moved()

    with pytest.raises(RuntimeError, match="mirror gone"):
        asyncio.run(
            heal(
                repo,
                _heal_cfg(),
                HEAD,
                ["src/a.cpp", "src/b.cpp"],
                embedder=_Emb(),
                ingest_file=ingest_file,
                show_file=show_file,
                round_files=1,
            )
        )
    assert repo.writes == ["name_table"], "an aborted heal records no finished repair"
    assert json.loads(repo.state["name_table"]["detail"])["files"] == 1


def test_a_heal_with_a_failed_file_records_the_names_but_no_finished_repair() -> None:
    """A file whose ingest failed may have retired a row before it stopped: the heal
    returns with the failure counted, moves the generation, and records no `repair_done`."""
    repo = _Generations()

    async def show_file(git_dir, sha, path, max_bytes=0):
        return b"int x;"

    async def ingest_file(*_a: Any, path: str = "", **_k: Any) -> Any:
        if path == "src/b.cpp":
            raise RuntimeError("failed after its first tombstone")
        return _Moved()

    res = asyncio.run(
        heal(
            repo,
            _heal_cfg(),
            HEAD,
            ["src/a.cpp", "src/b.cpp"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
        )
    )
    assert (res.files, res.errors) == (1, 1)
    assert repo.writes == ["name_table"]


def test_a_heal_that_raises_keeps_its_exception_when_the_state_write_fails() -> None:
    """A held model call ends the heal and the caller keeps its cursor by that
    exception; a failed `name_table` write does not replace it."""

    class _StateDown(_Repo):
        async def set_state(self, *_a: Any, **_k: Any) -> None:
            raise ConnectionError("down")

    async def show_file(git_dir, sha, path, max_bytes=0):
        return b"int x;"

    async def ingest_file(*_a: Any, **_k: Any) -> Any:
        raise LookupError("held")

    with (
        patch("server.code.app.index.reconcile.INGEST_HOLDS", LookupError),
        pytest.raises(LookupError, match="held"),
    ):
        asyncio.run(
            heal(
                _StateDown([]),
                _heal_cfg(),
                HEAD,
                ["src/a.cpp"],
                embedder=_Emb(),
                ingest_file=ingest_file,
                show_file=show_file,
            )
        )


def test_a_heal_that_wrote_nothing_leaves_the_generation() -> None:
    """Every path gone at head, or nothing to heal: no file was ingested, no row."""
    repo = _Generations()

    async def show_file(git_dir, sha, path, max_bytes=0):
        return None

    async def ingest_file(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("nothing to ingest")

    for paths in (["src/deleted.cpp"], []):
        res = asyncio.run(
            heal(
                repo,
                _heal_cfg(),
                HEAD,
                paths,
                embedder=_Emb(),
                ingest_file=ingest_file,
                show_file=show_file,
            )
        )
        assert res.files == 0
    assert repo.writes == [] and asyncio.run(repo.state_generation("o", "n")) == 0


class _RepoWithBlobs(_Repo):
    """A repo whose rows carry the blob sha: (path, indexed_commit, blob_sha)."""

    def __init__(self, rows3):
        super().__init__([(p, c) for p, c, _b in rows3])
        self.rows3 = rows3

    async def file_identities(self, org, ns):
        return self.rows3


def test_find_stale_paths_judges_blob_rows_by_one_ls_tree_and_the_rest_by_diffs():
    """A row that recorded its blob is stale iff head's blob
    differs and gone iff head lacks the path — no diff for it, no ceiling;
    a row with no recorded blob ('') still takes the diff walk. One ls-tree total."""
    rows3 = [
        ("src/same.cpp", "c1", "b-same"),
        ("src/changed.cpp", "c1", "b-old"),
        ("src/removed.cpp", "c1", "b-rm"),
        ("src/at_head_changed.cpp", HEAD, "b-old2"),  # at head by commit, blob says otherwise
        ("src/legacy.cpp", "c2", ""),  # no blob recorded: diff walk
        ("src/legacy_same.cpp", "c2", ""),
    ]
    tree = {
        "src/same.cpp": "b-same",
        "src/changed.cpp": "b-new",
        "src/at_head_changed.cpp": "b-new2",
        "src/legacy.cpp": "x",
        "src/legacy_same.cpp": "x",
        "src/new_unindexed.cpp": "y",
    }
    ls_calls: list[str] = []

    async def ls_tree_blobs(git_dir, sha):
        ls_calls.append(sha)
        return dict(tree)

    diff_calls: list[str] = []
    diff = _diff_factory(
        {"c2": {"src/legacy.cpp"}, "c1": {"src/changed.cpp", "src/same.cpp"}}, diff_calls
    )
    repo = _RepoWithBlobs(rows3)
    res = asyncio.run(
        find_stale_paths(repo, "/git", "o", "n", HEAD, diff_files=diff, ls_tree_blobs=ls_tree_blobs)
    )
    assert ls_calls == [HEAD], "one tree listing for every blob row"
    assert diff_calls == ["c2"], (
        "only the pre-960 rows' commit is diffed; c1 rows were judged by blob"
    )
    assert res.stale == ["src/at_head_changed.cpp", "src/changed.cpp", "src/legacy.cpp"]
    assert res.gone == ["src/removed.cpp"] and res.by_tree == 4
    assert res.paths_total == 6 and res.commits_distinct == 1 and not res.truncated


def test_find_stale_paths_falls_back_to_diffs_when_head_cannot_be_listed():
    rows3 = [("src/a.cpp", "c1", "b1"), ("src/b.cpp", "c1", "b2")]

    async def ls_tree_blobs(git_dir, sha):
        raise RuntimeError("bad object")

    calls: list[str] = []
    diff = _diff_factory({"c1": {"src/b.cpp"}}, calls)
    res = asyncio.run(
        find_stale_paths(
            _RepoWithBlobs(rows3),
            "/git",
            "o",
            "n",
            HEAD,
            diff_files=diff,
            ls_tree_blobs=ls_tree_blobs,
        )
    )
    assert calls == ["c1"] and res.stale == ["src/b.cpp"] and res.by_tree == 0 and res.gone == []


def test_the_result_records_whether_the_head_tree_was_read():
    rows3 = [("src/a.cpp", "c1", "b1")]

    async def broken(git_dir, sha):
        raise RuntimeError("bad object")

    async def listed(git_dir, sha):
        return {"src/a.cpp": "b1"}

    async def diff(git_dir, a, b):
        return []

    def run(ls_tree_blobs):
        return asyncio.run(
            find_stale_paths(
                _RepoWithBlobs(rows3),
                "/git",
                "o",
                "n",
                HEAD,
                diff_files=diff,
                ls_tree_blobs=ls_tree_blobs,
                in_scope=lambda p: True,
            )
        )

    assert run(broken).tree_ok is False
    assert run(listed).tree_ok is True


def test_file_row_records_the_blob_it_parsed():
    from server.code.app.index.ingest import _file_row
    from server.code.domain.git_blob import blob_sha

    src = b"int main() { return 0; }\n"
    row = _file_row(
        "o",
        "n",
        path="src/m.cpp",
        pf=None,
        source=src,
        commit_sha="c" * 40,
        chunk_count=0,
        error="",
    )
    assert row["blob_sha"] == blob_sha(src) and len(row["blob_sha"]) == 40


def test_missing_lists_in_scope_paths_at_head_the_index_has_no_row_for():
    """A widened prefix list or a file the walk never reached: every path at head
    inside the scope with no row is `missing`, with its blob; a path an earlier
    backfill refused at the same blob stays out, and comes back when its bytes change.
    A refusal of a path the head no longer holds, that has a row or that the scope
    excludes is retired; one of a path at another blob waits for the backfill."""
    rows3 = [("src/a.py", "c1", "b-a")]
    tree = {
        "src/a.py": "b-a",  # indexed
        "dev/new.py": "b-new",  # in scope, no row
        "Makefile": "b-mk",  # in scope, no row
        "vendor/x.py": "b-v",  # scope excludes it
        "vendor/y.bin": "b-y",  # scope excludes it, refused before
        "img/logo.bin": "b-bin",  # refused before at this blob
        "tools/blob.dat": "b-dat2",  # refused before at an older blob
    }

    async def ls_tree_blobs(git_dir, sha):
        return dict(tree)

    res = asyncio.run(
        find_stale_paths(
            _RepoWithBlobs(rows3),
            "/git",
            "o",
            "n",
            HEAD,
            ls_tree_blobs=ls_tree_blobs,
            in_scope=lambda p: not p.startswith("vendor/"),
            refusals={
                "img/logo.bin": "b-bin",
                "tools/blob.dat": "b-dat1",
                "old/gone.bin": "b-g",
                "src/a.py": "b-a0",
                "vendor/y.bin": "b-y",
            },
        )
    )
    assert res.missing == {"Makefile": "b-mk", "dev/new.py": "b-new", "tools/blob.dat": "b-dat2"}
    assert res.stale == [] and res.gone == []
    assert res.retired == {"old/gone.bin": "b-g", "src/a.py": "b-a0", "vendor/y.bin": "b-y"}


def test_a_head_that_cannot_be_listed_retires_no_refusal():
    """Without the head's tree no refusal is known to be gone, so each stays recorded."""

    async def ls_tree_blobs(git_dir, sha):
        raise RuntimeError("mirror busy")

    res = asyncio.run(
        find_stale_paths(
            _RepoWithBlobs([("src/a.py", "c1", "b-a")]),
            "/git",
            "o",
            "n",
            HEAD,
            diff_files=_diff_factory({}, []),
            ls_tree_blobs=ls_tree_blobs,
            in_scope=lambda p: True,
            refusals={"old/gone.bin": "b-g"},
        )
    )
    assert res.tree_ok is False and res.retired == {}


async def test_refusals_past_one_insert_are_written_whole_and_read_back() -> None:
    """A thousand refusals go in one insert and the rest in the next, and every path reads
    back with its blob; retiring them writes a tombstone for each."""
    from server.code.store.index import CodeRepo
    from tests.unit.ch_fake import RecordingCH

    table = "loom.code_ingest_refusals"
    ch = RecordingCH()
    ch.on(f"FROM {table} FINAL", lambda _sql, _params: ch.inserted(table))
    repo = CodeRepo(ch)
    refused = {f"bin/f{i:04}.dat": f"{i:040x}" for i in range(1001)}
    await repo.record_ingest_refusals("o", "n", refused)
    inserts = [s for s in ch.calls if s.kind == "insert" and s.table == table]
    assert [len(s.rows) for s in inserts] == [1000, 1]
    assert await repo.ingest_refusals("o", "n") == refused
    await repo.retire_ingest_refusals("o", "n", refused)
    tombstones = [r for r in ch.inserted(table) if r["tombstoned_at"] is not None]
    assert {r["path"]: r["blob_sha"] for r in tombstones} == refused


def test_missing_is_measured_even_when_no_row_recorded_a_blob():
    async def ls_tree_blobs(git_dir, sha):
        return {"src/a.cpp": "b1", "src/new.cpp": "b2"}

    res = asyncio.run(
        find_stale_paths(
            _RepoWithBlobs([("src/a.cpp", HEAD, "")]),
            "/git",
            "o",
            "n",
            HEAD,
            ls_tree_blobs=ls_tree_blobs,
            in_scope=lambda p: True,
        )
    )
    assert res.missing == {"src/new.cpp": "b2"} and res.by_tree == 0


def test_without_a_scope_nothing_is_missing_and_head_is_not_listed_for_it():
    calls: list[str] = []

    async def ls_tree_blobs(git_dir, sha):
        calls.append(sha)
        return {"src/new.cpp": "b2"}

    res = asyncio.run(
        find_stale_paths(
            _RepoWithBlobs([("src/a.cpp", HEAD, "")]),
            "/git",
            "o",
            "n",
            HEAD,
            ls_tree_blobs=ls_tree_blobs,
        )
    )
    assert res.missing == {} and calls == []


def test_heal_names_the_paths_it_indexed_nothing_for():
    class _Emb:
        model_name = "m"

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", ignore_file=""
        )

    async def show_file(git_dir, sha, path, max_bytes=0):
        return None if path == "gone.py" else b"x = 1\n"

    async def ingest_file(reads, org, ns, *, path, **kw):
        return SimpleNamespace(
            skipped=path == "blob.bin", chunks_new=0, chunks_moved=0, symbols_moved=0
        )

    out = asyncio.run(
        heal(
            _Repo([]),
            _Cfg(),
            HEAD,
            ["a.py", "blob.bin", "gone.py"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
            round_files=0,
        )
    )
    assert sorted(out.skipped_paths) == ["blob.bin", "gone.py"] and out.files == 2


def test_backfill_ingests_up_to_the_limit_and_returns_what_ingest_refused():
    from server.code.app.index.reconcile import backfill_missing

    seen: list[list[str]] = []

    async def heal_fn(repo, cfg, head, paths, **kw):
        seen.append(list(paths))
        return HealResult(files=len(paths), attempted=len(paths), skipped_paths=["b.bin"])

    missing = {"a.py": "b1", "b.bin": "b2", "c.py": "b3"}
    healed, refused = asyncio.run(
        backfill_missing(None, None, HEAD, missing, limit=2, embedder=None, heal_fn=heal_fn)
    )
    assert seen == [["a.py", "b.bin"]] and refused == {"b.bin": "b2"}
    assert asyncio.run(
        backfill_missing(None, None, HEAD, missing, limit=0, embedder=None, heal_fn=heal_fn)
    ) == (None, {})


@pytest.mark.asyncio
async def test_reconcile_backfills_missing_paths_before_the_stale_heal_and_records_refusals(
    monkeypatch,
):
    """A path with no row answers nothing and a stale one answers older content, so the
    missing paths take the heal budget first, even when the stale paths alone would use all
    of it."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 3)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    class _Found:
        stale = ["src/a.cpp", "src/b.cpp", "src/c.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 3, 10, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired = {"gone.bin": "b9"}
        missing = {"dev/x.py": "b1", "logo.bin": "b2"}

    find_kw: dict[str, Any] = {}
    heals: list[list[str]] = []

    async def find(*a, **k):
        find_kw.update(k)
        return _Found()

    async def do_heal(repo, cfg, head, paths, **k):
        heals.append(list(paths))
        skipped = [p for p in paths if p.endswith(".bin")]
        return HealResult(
            files=len(paths),
            attempted=len(paths),
            skipped_paths=skipped,
            read_hits=1,
            read_misses=2,
        )

    repo = _Repo([])
    repo.refused = {"old": "b0", "gone.bin": "b9"}
    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, result)
    assert find_kw["refusals"] == {"old": "b0", "gone.bin": "b9"}
    assert find_kw["in_scope"]("dev/x.py")
    assert heals == [["dev/x.py", "logo.bin"], ["src/a.cpp"]], "missing first"
    assert (result.files_planned, result.files_done) == (3, 3)
    assert (result.read_hits, result.read_misses) == (2, 4)  # both heals' resolution reads
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert (detail["missing"], detail["backfilled"], detail["healed"]) == (0, 1, 1)
    assert repo.state["reconcile"]["value"] == "2"  # the stale paths left
    assert repo.refused == {"old": "b0", "logo.bin": "b2"} and "unindexable" not in detail
    assert repo.retired == {"gone.bin": "b9"}


def _found(missing: dict[str, str], stale: list[str], gone: list[str] | None = None) -> Any:
    """A `find_stale_paths` answer over 10 paths at one commit."""
    return SimpleNamespace(
        stale=stale,
        missing=missing,
        stale_count=len(stale),
        paths_total=10,
        commits_distinct=1,
        commits_checked=1,
        commits_failed=0,
        truncated=False,
        took_ms=1,
        retired={},
        gone=gone or [],
    )


async def _reconcile(monkeypatch, found: Any, heal_fn: Any, *, count: int) -> Any:
    """One reconcile that measures `found`, runs `heal_fn` as both heals with a count of
    `count`, and records the paths it sends to the tombstone step: (repo, pass result,
    tombstoned)."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", count)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    repo, result, tombstoned = _Repo([]), ingest_budget.CodeIngestResult(), []

    async def find(*a, **k):
        return found

    async def tombstone(_repo, _cfg, _head, paths):
        tombstoned.extend(paths)
        return []

    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=heal_fn),
        patch("server.code.app.index.ingest_pass._tombstone_gone", new=tombstone),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, cfg, HEAD, result)
    return repo, result, tombstoned


@pytest.mark.asyncio
async def test_missing_paths_past_the_heal_budget_leave_the_stale_and_gone_paths_waiting(
    monkeypatch,
):
    """More missing paths than one run ingests take the whole budget: no stale path is
    healed and no gone path tombstoned in that run."""
    heals: list[list[str]] = []

    async def do_heal(repo, cfg, head, paths, **k):
        heals.append(list(paths))
        return HealResult(files=len(paths), attempted=len(paths))

    found = _found({"x.py": "b1", "y.py": "b2", "z.py": "b3"}, ["src/a.cpp"], gone=["old.py"])
    repo, result, tombstoned = await _reconcile(monkeypatch, found, do_heal, count=2)
    assert heals == [["x.py", "y.py"]]
    assert tombstoned == []
    assert (result.files_planned, result.files_done, result.partial) == (2, 2, False)
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert (detail["missing"], detail["backfilled"], detail["healed"]) == (1, 2, 0)
    assert detail["gone"] == 1
    assert repo.state["reconcile"]["value"] == "1"


@pytest.mark.asyncio
async def test_a_missing_path_the_backfill_fails_leaves_its_slot_to_the_stale_heal(monkeypatch):
    """A missing path whose ingest fails without a refusal spends no slot of the count: the
    stale heal gets it, so failing missing paths do not starve the stale ones."""
    heals: list[list[str]] = []

    async def do_heal(repo, cfg, head, paths, **k):
        heals.append(list(paths))
        if paths == ["x.py", "y.py"]:  # the backfill: y.py fails to ingest
            return HealResult(files=1, errors=1, attempted=2)
        return HealResult(files=len(paths), attempted=len(paths))

    found = _found({"x.py": "b1", "y.py": "b2"}, ["src/a.cpp", "src/b.cpp"])
    repo, _, _ = await _reconcile(monkeypatch, found, do_heal, count=2)
    assert heals == [["x.py", "y.py"], ["src/a.cpp"]]
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert (detail["backfilled"], detail["missing"], detail["healed"]) == (1, 1, 1)
    assert repo.state["reconcile"]["value"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing", "stale", "counts", "stale_left"),
    [
        ({"x.py": "b1", "y.py": "b2", "z.py": "b3"}, ["src/a.cpp"], (2, 1, 0), "1"),
        ({}, ["src/a.cpp", "src/b.cpp", "src/c.cpp"], (0, 0, 1), "2"),
    ],
    ids=["backfill", "stale heal"],
)
async def test_a_heal_the_pass_budget_stopped_runs_no_heal_after_it_and_still_tombstones(
    monkeypatch, missing, stale, counts, stale_left
):
    """The pass budget stops the first heal of the run, the backfill or the stale heal,
    after two of its three paths: no stale heal runs after a stopped backfill, the gone path
    is still tombstoned within what the heal left of the count (a tombstone reads no file),
    and the pass row counts the stopped heal's paths and records its cut. `counts` is the
    detail's (missing, backfilled, healed)."""
    heals: list[list[str]] = []

    async def do_heal(repo, cfg, head, paths, **k):
        heals.append(list(paths))
        return HealResult(files=1, attempted=2, partial=True)

    found = _found(missing, stale, gone=["old.py"])
    repo, result, tombstoned = await _reconcile(monkeypatch, found, do_heal, count=5)
    first_heal = list(missing) if missing else stale
    assert heals == [first_heal]
    assert tombstoned == ["old.py"]
    assert (result.files_planned, result.files_done, result.resume) == (3, 2, "o/n:heal@2/3")
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert (detail["missing"], detail["backfilled"], detail["healed"]) == counts
    assert detail["gone"] == 1
    assert repo.state["reconcile"]["value"] == stale_left


@pytest.mark.asyncio
async def test_a_reconcile_that_finds_only_missing_paths_logs_what_it_backfilled(
    monkeypatch, caplog
):
    """With no stale path the reconcile still logs its line: the paths it backfilled, those
    ingest refused and the paths still missing."""

    async def do_heal(repo, cfg, head, paths, **k):
        return HealResult(files=len(paths), attempted=len(paths))

    found = _found({"x.py": "b1", "y.py": "b2", "z.py": "b3"}, [])
    with caplog.at_level("WARNING", logger="loom.workers.code_ingest"):
        await _reconcile(monkeypatch, found, do_heal, count=2)
    assert "0 of 10 paths stale" in caplog.text
    assert "healed 0; 2 backfilled, 0 refused, 1 still missing" in caplog.text


@pytest.mark.asyncio
async def test_a_reconcile_that_refuses_every_missing_path_counts_no_missing(monkeypatch, caplog):
    """A first index whose unruly files are all refused records no heal debt: each was
    taken on, answered, and recorded as refused, and its line counts them."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    class _Found:
        stale: list[str] = []
        stale_count, paths_total, commits_distinct, commits_checked = 0, 10, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired: dict[str, str] = {}
        missing = {"logo.bin": "b1", "model.gguf": "b2"}

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo, cfg, head, paths, **k):
        return HealResult(files=len(paths), attempted=len(paths), skipped_paths=list(paths))

    repo = _Repo([])
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
        caplog.at_level("WARNING", logger="loom.workers.code_ingest"),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, ingest_budget.CodeIngestResult())
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert "healed 0; 0 backfilled, 2 refused, 0 still missing" in caplog.text
    assert detail["missing"] == 0, "a refused file was answered, not left owed"
    assert repo.refused == {"logo.bin": "b1", "model.gguf": "b2"}
    assert detail["backfilled"] == 0


# A backfill's sources: a file ingest indexes, a binary the denylist refuses, and a file of
# no language.
_BACKFILL_SOURCES = {
    "a.py": b"def f():\n    return 1\n",
    "logo.bin": b"PAR1\x00\x01\x02",
    "notes.zzq": b"hello\n",
}


class _Killed(BaseException):
    """The pass dies here: nothing after it runs."""


class _BackfillRepo(_Repo):
    """`_Repo` with the symbols an ingest wrote."""

    def __init__(self) -> None:
        super().__init__([])
        self.symbols: dict[str, list[dict[str, str]]] = {}

    async def live_symbols_for_paths(self, org, ns, paths, tier="treesitter"):
        return {p: self.symbols.get(p, []) for p in paths}


def _owed_paths(repo: _Repo) -> dict[str, Any]:
    from server.code.app.index.dependents import OWED_KEY

    row = repo.state.get(OWED_KEY)
    return json.loads(row["detail"])["paths"] if row else {}


@pytest.mark.asyncio
async def test_a_heal_owes_each_round_its_paths_before_it_reads_one(monkeypatch):
    """`before_write` takes each round's paths before the round's first blob read, so an
    oversize binary, whose refusal retires its rows as the blob is read, is owed first
    too."""
    import types

    from server.code.app.index import ingest
    from server.code.app.index.gitrepo import BlobTooLarge
    from server.code.app.index.ingest_stats import FileIngestStats

    events: list[tuple[str, Any]] = []

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> Any:
        if path == ".loomignore":
            return None  # the ignore file the denylist reads first
        events.append(("read", path))
        if path == "big.bin":
            raise BlobTooLarge(path, 10**9, "b" * 40, max_bytes, b"\x00\x01\x02")
        return _BACKFILL_SOURCES.get(path)

    async def tombstone_file(repo: Any, org: str, ns: str, *, path: str, **_k: Any) -> Any:
        events.append(("retire", path))
        return FileIngestStats(path=path)

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **_k: Any) -> Any:
        events.append(("ingest", path))
        return types.SimpleNamespace(chunks_new=0, chunks_moved=0, symbols_moved=0)

    async def before_write(paths: list[str]) -> None:
        events.append(("owe", paths))

    monkeypatch.setattr(ingest, "tombstone_file", tombstone_file)
    out = await heal(
        _BackfillRepo(),
        repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from=""),
        HEAD,
        ["a.py", "logo.bin", "big.bin", "notes.zzq"],
        embedder=types.SimpleNamespace(model_name="m"),
        ingest_file=ingest_file,
        show_file=show_file,
        round_files=2,
        before_write=before_write,
    )
    assert out.rounds == 2
    owes = [i for i, (kind, _) in enumerate(events) if kind == "owe"]
    assert [events[i] for i in owes] == [
        ("owe", ["a.py", "logo.bin"]),
        ("owe", ["big.bin", "notes.zzq"]),
    ]
    assert sorted(events[owes[0] + 1 : owes[1]]) == [
        ("ingest", "a.py"),
        ("ingest", "logo.bin"),
        ("read", "a.py"),
        ("read", "logo.bin"),
    ]
    assert sorted(events[owes[1] + 1 :]) == [
        ("ingest", "notes.zzq"),
        ("read", "big.bin"),
        ("read", "notes.zzq"),
        ("retire", "big.bin"),
    ]


def _backfill_reconcile(monkeypatch: pytest.MonkeyPatch, repo: _BackfillRepo, ingest_file: Any):
    """`_maybe_reconcile` over a head whose only work is the three missing
    `_BACKFILL_SOURCES`, run through the real heal with `ingest_file`."""
    from server.code.app.index import gitrepo, ingest
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_round_files", 5)

    class _Found:
        stale: list[str] = []
        stale_count, paths_total, commits_distinct, commits_checked = 0, 3, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired: dict[str, str] = {}
        missing = {"a.py": "b1", "logo.bin": "b2", "notes.zzq": "b3"}

    async def find(*_a: Any, **_k: Any) -> Any:
        return _Found()

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> Any:
        return _BACKFILL_SOURCES.get(path)

    monkeypatch.setattr("server.code.app.index.reconcile.find_stale_paths", find)
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: type("E", (), {"model_name": "m"})()
    )
    cfg = repo_config(
        org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
    )
    return w._maybe_reconcile(repo, cfg, HEAD, ingest_budget.CodeIngestResult())


def _ingest_writing(repo: _BackfillRepo, events: list[tuple[str, Any]]) -> Any:
    """A fake `ingest_file` that writes `a.py`'s symbol and refuses the others, noting what
    the owed record held when each file's ingest began."""
    import types

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **_k: Any) -> Any:
        events.append((path, sorted(_owed_paths(repo))))
        if path == "a.py":
            repo.symbols[path] = [{"name": "f", "symbol_id": "id-f"}]
        return types.SimpleNamespace(
            chunks_new=0, chunks_moved=0, symbols_moved=0, skipped=path != "a.py"
        )

    return ingest_file


@pytest.mark.asyncio
async def test_a_reconcile_backfill_owes_every_path_of_its_round(monkeypatch):
    """A backfill owes each path of a round before the round's rows are written: the file it
    indexes, and the binary and the file of no language whose earlier symbols, if any were
    left, ingest retires. The dependents step runs from that record."""
    repo = _BackfillRepo()
    events: list[tuple[str, Any]] = []
    stepped: list[tuple[list[str], bool]] = []

    async def resolve(_repo: Any, _cfg: Any, _head: str, owed: dict[str, Any], **k: Any):
        stepped.append((sorted(owed), k["at_head"]))  # at the head it healed at
        return None

    monkeypatch.setattr("server.code.app.index.reconcile.resolve_owed_dependents", resolve)
    await _backfill_reconcile(monkeypatch, repo, _ingest_writing(repo, events))
    owed = ["a.py", "logo.bin", "notes.zzq"]
    assert sorted(events) == [("a.py", owed), ("logo.bin", owed), ("notes.zzq", owed)], (
        "owed before any file of its round is ingested"
    )
    assert stepped == [(owed, True)]
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["backfilled"] == 1 and detail["missing"] == 0
    assert repo.refused == {"logo.bin": "b2", "notes.zzq": "b3"}


@pytest.mark.asyncio
@pytest.mark.parametrize("dies", ["before_its_rows", "before_its_step"])
async def test_a_pass_killed_after_a_backfilled_file_is_owed_leaves_its_step_owed(
    monkeypatch, dies
):
    """The pass dies after the backfill owed `a.py` with the rest of its round: before its
    rows are written, or after them and before the dependents step. Either way the owed
    record holds `a.py` with the symbols it had (none), so the next reconcile runs the step
    from that record before anything else, and the step's delta holds what the write
    added."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index.reconcile import changes_since, symbol_keys

    repo = _BackfillRepo()
    events: list[tuple[str, Any]] = []
    writes = _ingest_writing(repo, events)

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **k: Any) -> Any:
        if dies == "before_its_rows" and path == "a.py":
            raise _Killed
        return await writes(reads, org, ns, path=path, **k)

    async def resolve(*_a: Any, **_k: Any) -> None:
        raise _Killed

    monkeypatch.setattr("server.code.app.index.reconcile.resolve_owed_dependents", resolve)
    with pytest.raises(_Killed):
        await _backfill_reconcile(monkeypatch, repo, ingest_file)
    assert _owed_paths(repo) == {"a.py": [], "logo.bin": [], "notes.zzq": []}
    assert "reconcile" not in repo.state, "the pass died before the reconcile recorded"

    retried: list[dict[str, Any]] = []

    async def retry(_repo: Any, _cfg: Any, _rev: str, owed: dict[str, Any], *_a: Any) -> None:
        retried.append(dict(owed))

    monkeypatch.setattr(w, "_retry_owed", retry)
    await _backfill_reconcile(monkeypatch, repo, ingest_file)
    assert retried == [{"a.py": [], "logo.bin": [], "notes.zzq": []}], "the step runs again"
    delta = changes_since(retried[0], await symbol_keys(repo, "o", "n", ["a.py"]))
    added = {n for s in delta for n in s.symbol_names_added}
    assert added == (set() if dies == "before_its_rows" else {"f"})


@pytest.mark.asyncio
async def test_the_missing_count_keeps_only_the_paths_the_backfill_did_not_take_on(monkeypatch):
    """The backfill tries `paths[:limit]`; the count is what that left untried, not the
    whole missing population."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 2)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    class _Found:
        stale: list[str] = []
        stale_count, paths_total, commits_distinct, commits_checked = 0, 10, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired: dict[str, str] = {}
        missing = {"a.py": "b1", "b.py": "b2", "c.py": "b3", "d.py": "b4"}

    taken: list[list[str]] = []

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo, cfg, head, paths, **k):
        taken.append(list(paths))
        return HealResult(files=len(paths), attempted=len(paths))

    repo = _Repo([])
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, ingest_budget.CodeIngestResult())
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert taken == [["a.py", "b.py"]], "the budget, not the whole missing set"
    assert detail["missing"] == 2, "the four found less the two the pass took on"
    assert repo.refused == {}


@pytest.mark.asyncio
async def test_a_pass_that_refuses_more_than_2000_paths_records_every_one(monkeypatch):
    """The refusal record has no cap: a pass that refuses 2,001 files records each one,
    so none is missing to the next measure of the same commit."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 2001)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    class _Found:
        stale: list[str] = []
        stale_count, paths_total, commits_distinct, commits_checked = 0, 2001, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired: dict[str, str] = {}
        missing = {f"asset{i:04d}.bin": f"b{i:04d}" for i in range(2001)}

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo, cfg, head, paths, **k):
        return HealResult(files=len(paths), attempted=len(paths), skipped_paths=list(paths))

    repo = _Repo([])
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, ingest_budget.CodeIngestResult())
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert repo.refused == _Found.missing
    assert detail["missing"] == 0
    assert detail["backfilled"] == 0


@pytest.mark.asyncio
async def test_refusals_an_older_build_kept_in_its_map_are_read_once_and_recorded(monkeypatch):
    """During a rolling upgrade the refusals an older build made are only in its map in the
    reconcile record. The first reconciliation here finds those paths missing, reads each
    once, owes none of them and records the refusals; the next one reads none of them."""
    import types

    from server.code.app.index import gitrepo, ingest
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_round_files", 5)
    sources = {"assets/blob": b"PAR1\x00\x01\x02", "notes.zzq": b"hello\n"}
    tree = {"assets/blob": "b1", "notes.zzq": "b2"}
    read: list[str] = []

    async def ls_tree_blobs(git_dir: str, sha: str) -> dict[str, str]:
        return dict(tree)

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> Any:
        read.append(path)
        return sources.get(path)

    async def ingest_file(reads: Any, org: str, ns: str, *, path: str, **_k: Any) -> Any:
        return types.SimpleNamespace(chunks_new=0, chunks_moved=0, symbols_moved=0, skipped=True)

    monkeypatch.setattr(gitrepo, "ls_tree_blobs", ls_tree_blobs)
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: type("E", (), {"model_name": "m"})()
    )
    cfg = repo_config(
        org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
    )
    repo = _BackfillRepo()
    repo.state["reconcile"] = {"value": "0", "detail": json.dumps({"unindexable": tree})}

    await w._maybe_reconcile(repo, cfg, HEAD, ingest_budget.CodeIngestResult())
    assert sorted(p for p in read if p in tree) == sorted(tree)
    assert repo.refused == tree
    assert _owed_paths(repo) == {}
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["missing"] == 0 and "unindexable" not in detail

    read.clear()
    await w._maybe_reconcile(repo, cfg, HEAD, ingest_budget.CodeIngestResult())
    assert [p for p in read if p in tree] == []
    assert repo.refused == tree
    assert json.loads(repo.state["reconcile"]["detail"])["missing"] == 0


@pytest.mark.asyncio
async def test_the_count_does_not_subtract_a_path_that_was_never_ingested(monkeypatch):
    """`skipped_paths` holds both files the ingest refused (counted in `files`)
    and paths whose source could not be read (not counted). Only the former is a
    refusal the record keeps; subtracting both over-counts what is owed."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 10)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    class _Found:
        stale: list[str] = []
        stale_count, paths_total, commits_distinct, commits_checked = 0, 3, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired: dict[str, str] = {}
        missing = {"a.bin": "b1", "b.bin": "b2", "c.bin": "b3"}

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo, cfg, head, paths, **k):
        return HealResult(
            files=2,
            attempted=3,
            skipped_paths=["b.bin", "c.bin"],
            no_source=1,
            no_source_paths=["c.bin"],
        )

    repo = _Repo([])
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, ingest_budget.CodeIngestResult())
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["missing"] == 1, "git lists c.bin and its blob read answered missing: owed"
    assert detail["blob_missing"] == 1
    assert repo.refused == {"b.bin": "b2"}, "an unreadable blob is not a refusal"
    assert detail["backfilled"] == 1, "the no-source path was never in `files`"


@pytest.mark.asyncio
async def test_cancelled_peers_stay_owed_and_do_not_look_indexed(monkeypatch):
    """`attempted` advances before the round is gathered; peers a cancellation
    dropped were never in `files`, `errors` or `skipped_paths`, so they stay owed."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    class _Found:
        stale: list[str] = []
        stale_count, paths_total, commits_distinct, commits_checked = 0, 4, 1, 1
        commits_failed, truncated, took_ms = 0, False, 1
        retired: dict[str, str] = {}
        missing = {"a.py": "b1", "b.bin": "b2", "c.py": "b3", "d.py": "b4"}

    _Found.tree = {}
    _Found.in_scope = staticmethod(lambda _p: True)

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo, cfg, head, paths, **k):
        assert list(paths) == list(_Found.missing)
        return HealResult(files=2, attempted=4, skipped_paths=["b.bin"])

    repo = _Repo([])
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, _Cfg(), HEAD, ingest_budget.CodeIngestResult())
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["missing"] == 2, "the two cancelled peers are still owed"
    assert detail["backfilled"] == 1, "only one file was indexed"
    assert repo.refused == {"b.bin": "b2"}


def test_the_cli_heal_re_resolves_the_dependents_of_what_it_healed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom code reconcile --heal` leaves its files no longer stale, so no later
    reconcile rebuilds what they changed in the name table: the CLI records the files
    before it heals them and runs the dependents step from the rows against that
    record, then clears it. The clear is its last state write, after the step's own
    writes, so a reader keyed on the newest state row sees them."""
    import argparse
    import types
    from unittest.mock import AsyncMock

    from server.cli import code_maintenance
    from server.code.app.index import dependents, gitrepo, reconcile
    from server.code.store import index as code_index
    from server.core import ch as ch_mod
    from server.embedding import embedder as embedder_mod

    head = "h" * 40
    cfg = types.SimpleNamespace(org="o", namespace="n", git_dir="/g", git_branch="main")
    stats = [types.SimpleNamespace(path="src/a.py")]
    healed = types.SimpleNamespace(
        files=1, chunks_new=0, chunks_moved=0, symbols_moved=0, errors=0, file_stats=stats
    )
    seen: dict[str, Any] = {}

    async def find(*_a: Any, **_k: Any) -> Any:
        return reconcile.ReconcileResult(head=head, stale=["src/a.py"])

    async def do_heal(_repo: Any, _cfg: Any, _head: str, paths: list[str], **_k: Any) -> Any:
        assert paths == ["src/a.py"]
        events.append("heal")
        return healed

    async def resolve(_repo: Any, cfg_: Any, head_: str, stats_: Any, **kw: Any) -> Any:
        seen.update(cfg=cfg_, head=head_, stats=stats_, at_head=kw["at_head"])
        events.append("step")
        kw["result"].closure_resolved += 1
        return dependents.DependentsResult(candidates=2, reingested=2)

    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", AsyncMock())
    monkeypatch.setattr(ch_mod, "get_client", lambda: object())
    held_leases(monkeypatch)
    repo = _Repo([])
    events: list[str] = []
    write = repo.set_state

    async def logged(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        events.append(key)
        await write(org, ns, key, value, detail)

    monkeypatch.setattr(repo, "set_state", logged)
    monkeypatch.setattr(repo, "rewrite_state", logged)
    monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    monkeypatch.setattr(reconcile, "find_stale_paths", find)
    monkeypatch.setattr(reconcile, "heal", do_heal)
    monkeypatch.setattr(reconcile, "resolve_heal_dependents", resolve, raising=False)
    monkeypatch.setattr(
        embedder_mod, "get_embedder", lambda: types.SimpleNamespace(model_name="m-real")
    )
    args = argparse.Namespace(heal=True, no_fetch=True, max_commits=10, show=0, limit=0)

    assert asyncio.run(code_maintenance._reconcile(args)) == 0
    assert (seen["cfg"], seen["head"], seen["at_head"]) == (cfg, head, True)
    assert [s.path for s in seen["stats"]] == ["src/a.py"], "the healed path, from the record"
    assert json.loads(repo.state[dependents.OWED_KEY]["detail"])["paths"] == {}
    assert events == ["dependents_owed", "heal", "step", "dependents_owed"], (
        "recorded before the heal, cleared after the step"
    )


def test_a_cli_heal_runs_an_earlier_record_at_its_revision_and_its_own_at_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record an earlier step left runs first, at the revision it holds, which may sit
    behind rows a later heal wrote, so its dependents are checked for a newer commit; the
    heal's own step runs at the tip it healed at, past which no row was written."""
    import argparse
    import types
    from unittest.mock import AsyncMock

    from server.cli import code_maintenance
    from server.code.app.index import dependents, gitrepo, reconcile
    from server.code.store import index as code_index
    from server.core import ch as ch_mod
    from server.embedding import embedder as embedder_mod

    head, older = "h" * 40, "e" * 40
    cfg = types.SimpleNamespace(org="o", namespace="n", git_dir="/g", git_branch="main")
    steps: list[tuple[str, bool]] = []

    async def find(*_a: Any, **_k: Any) -> Any:
        return reconcile.ReconcileResult(head=head, stale=["src/a.py"])

    async def do_heal(_repo: Any, _cfg: Any, _head: str, paths: list[str], **_k: Any) -> Any:
        return types.SimpleNamespace(
            files=len(paths), chunks_new=0, chunks_moved=0, symbols_moved=0, errors=0
        )

    async def resolve(_repo: Any, _cfg: Any, head_: str, _stats: Any, **kw: Any) -> Any:
        steps.append((head_, kw["at_head"]))
        return dependents.DependentsResult()

    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", AsyncMock())
    monkeypatch.setattr(ch_mod, "get_client", lambda: object())
    held_leases(monkeypatch)
    repo = _Repo([])
    asyncio.run(dependents.owe(repo, "o", "n", {"src/z.py": []}, sha=older))
    monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    monkeypatch.setattr(reconcile, "find_stale_paths", find)
    monkeypatch.setattr(reconcile, "heal", do_heal)
    monkeypatch.setattr(reconcile, "resolve_heal_dependents", resolve, raising=False)
    monkeypatch.setattr(
        embedder_mod, "get_embedder", lambda: types.SimpleNamespace(model_name="m-real")
    )
    args = argparse.Namespace(heal=True, no_fetch=True, max_commits=10, show=0, limit=0)

    assert asyncio.run(code_maintenance._reconcile(args)) == 0
    assert steps == [(older, False), (head, True)]


@pytest.mark.parametrize("failure", ["partial", "outright", "settle", "held"])
def test_a_cli_heal_whose_step_queues_failed_paths_heals_its_next_batch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    """A dependents step that ran but failed on some of its paths queued them and
    cleared the batch's record, so `loom code reconcile --heal` goes on to its next
    batch; it still exits 1. Only a step that failed outright, or failed to clear its
    record, or a heal a held file-row write stopped, stops the run, its record kept for the
    next, and exits 1 too."""
    import argparse
    import types
    from unittest.mock import AsyncMock

    from server.cli import code_maintenance
    from server.code.app.index import dependents, gitrepo, reconcile
    from server.code.store import index as code_index
    from server.code.store.index.base import FileRowsHeld
    from server.core import ch as ch_mod
    from server.embedding import embedder as embedder_mod
    from server.settings import settings

    head = "h" * 40
    cfg = types.SimpleNamespace(org="o", namespace="n", git_dir="/g", git_branch="main")
    heals: list[list[str]] = []

    async def find(*_a: Any, **_k: Any) -> Any:
        return reconcile.ReconcileResult(head=head, stale=["src/a.py", "src/b.py"])

    async def do_heal(_repo: Any, _cfg: Any, _head: str, paths: list[str], **_k: Any) -> Any:
        heals.append(list(paths))
        if failure == "held":
            raise FileRowsHeld("the file-rows fence of o/n is held: busy")
        return types.SimpleNamespace(
            files=len(paths), chunks_new=0, chunks_moved=0, symbols_moved=0, errors=0
        )

    async def resolve(_repo: Any, _cfg: Any, _head: str, _stats: Any, **kw: Any) -> Any:
        if failure == "outright":
            kw["result"].errors.append(f"{head[:12]} dependents: RuntimeError")
            raise RuntimeError("ch down")
        if failure == "settle":
            return dependents.DependentsResult(candidates=2, reingested=2)
        kw["result"].errors.append(f"{head[:12]} dependents: 1 path(s) failed")
        return dependents.DependentsResult(candidates=2, reingested=1, queued=1)

    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 1)
    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", AsyncMock())
    monkeypatch.setattr(ch_mod, "get_client", lambda: object())
    held_leases(monkeypatch)
    repo = _Repo([])
    monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    monkeypatch.setattr(reconcile, "find_stale_paths", find)
    monkeypatch.setattr(reconcile, "heal", do_heal)
    monkeypatch.setattr(reconcile, "resolve_heal_dependents", resolve, raising=False)
    monkeypatch.setattr(
        embedder_mod, "get_embedder", lambda: types.SimpleNamespace(model_name="m-real")
    )

    async def no_settle(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("ch down")

    if failure == "settle":
        monkeypatch.setattr(dependents, "settle_owed", no_settle)
    args = argparse.Namespace(heal=True, no_fetch=True, max_commits=10, show=0, limit=0)

    assert asyncio.run(code_maintenance._reconcile(args)) == 1, "the failure is reported"
    if failure == "held":
        assert "heal stopped at 0/2: the file-rows fence of o/n is held" in capsys.readouterr().err
    if failure != "partial":
        assert heals == [["src/a.py"]], "the run stops at the failed step"
        assert list(json.loads(repo.state[dependents.OWED_KEY]["detail"])["paths"]) == [
            "src/a.py"
        ], "its record stays"
    else:
        assert heals == [["src/a.py"], ["src/b.py"]], "the second batch is healed"
        assert json.loads(repo.state[dependents.OWED_KEY]["detail"])["paths"] == {}


def test_a_heal_names_the_paths_it_reached_in_its_finished_repair() -> None:
    """A heal that stops at its budget attests only to what the reached round wrote."""
    import time

    repo = _Generations()

    async def show_file(git_dir, sha, path, max_bytes=0):
        return b"int x;"

    async def ingest_file(reads, org, ns, *, path, **_kw):
        await reads.insert_rows(
            "code_files",
            [{"org": org, "namespace": ns, "path": path, "version": 1, "tombstoned_at": True}],
        )
        await asyncio.sleep(0.1)
        return _Moved()

    res = asyncio.run(
        heal(
            repo,
            _heal_cfg(),
            HEAD,
            ["src/a.cpp", "src/b.cpp", "src/c.cpp"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
            round_files=1,
            stop_after=time.monotonic() + 0.05,
        )
    )
    assert res.partial and res.attempted == 1
    assert {row.path for row in repo.repair_done} == {"src/a.cpp"}


def test_an_indexed_path_the_entry_rules_refuse_is_gone_not_stale():
    """A row says what was indexed, not what the entry's rules now take. When the scope
    refuses an indexed path — a prefix list edited, an ignore file narrowed — the path is
    judged gone, so the reconcile tombstones it instead of healing it; the head tree alone
    never says so, because the path is still there at the blob the row recorded. A caller
    that reads no rules cannot judge it at all."""
    rows3 = [("src/a.py", HEAD, "b-a"), ("vendor/x.py", HEAD, "b-v")]

    async def ls_tree_blobs(git_dir, sha):
        return {"src/a.py": "b-a", "vendor/x.py": "b-v"}

    res = asyncio.run(
        find_stale_paths(
            _RepoWithBlobs(rows3),
            "/git",
            "o",
            "n",
            HEAD,
            ls_tree_blobs=ls_tree_blobs,
            in_scope=lambda p: not p.startswith("vendor/"),
        )
    )
    assert res.dropped == ["vendor/x.py"]
    assert res.gone == ["vendor/x.py"], "reported with the paths head no longer has"
    assert res.stale == [] and res.missing == {}, "nothing to heal, nothing to backfill"

    unscoped = asyncio.run(
        find_stale_paths(_RepoWithBlobs(rows3), "/git", "o", "n", HEAD, ls_tree_blobs=ls_tree_blobs)
    )
    assert unscoped.dropped == [] and unscoped.gone == [], "no rules read, no judgement"


@pytest.mark.asyncio
async def test_a_branch_added_while_an_older_worker_serves_settles_no_path_its_rules_exclude(
    monkeypatch,
):
    """Both builds serve. This one adds a branch that inherits the source entry's
    `.indexignore`; a worker of the older build picks the branch up first and bootstraps
    it under `.loomignore`, the only profile it has, so `excluded.py` is indexed at head's
    blob. Nothing is stale by blob and nothing is gone by the tree, so the rules have to
    say it: the reconcile reports the row dropped and gone, and the pass tombstones it —
    the path never settles as a row of the branch."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.denylist import scope_at
    from server.code.app.index.repo_registry import indexing_columns, row_to_config
    from server.code.app.repo_admin import inherited_rules
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    src = repo_config(org="o", namespace="main", path_prefixes=("",), ignore_file=".indexignore")
    rules = inherited_rules(src)
    row = {
        "org": "o",
        "namespace": "pr-1",
        "repo": "Org/Repo",
        "git_remote": "",
        "git_branch": "b",
        "row_kind": "page",
        "base_namespace": "main",
        "classification": "standard",
        "join_policy": "open",
        "path_prefixes": rules["path_prefixes"],
        "exclude": rules["exclude"],
        "exclude_generated": rules["exclude_generated"],
        "scip_producer": rules["scip_producer"],
        **indexing_columns(src),
    }
    cfg = row_to_config(row)
    assert cfg.ignore_file == ".indexignore", "the row carries the rules this build wrote"
    # The columns an older build's SELECT returns: none of them say how the entry indexes.
    old_row = {k: v for k, v in row.items() if k not in indexing_columns(src)}
    old = row_to_config(old_row)
    assert old.ignore_file == ".loomignore", "the older reader has only the default profile"

    async def show_file(git_dir, sha, path, **_kwargs):
        return {".indexignore": b"excluded.py\n"}.get(path, b"")

    with patch("server.code.app.index.gitrepo.show_file", new=show_file):
        old_scope, new_scope = await scope_at(old, HEAD), await scope_at(cfg, HEAD)
    assert old_scope("excluded.py"), "the older profile lets the path through"
    assert not new_scope("excluded.py"), "the stored rules refuse it"

    tree = {"excluded.py": "b-ex", "kept.py": "b-k"}

    async def ls_tree_blobs(git_dir, sha):
        return dict(tree)

    tombstoned: list[str] = []

    async def capture(_repo, _cfg, _head, paths):
        tombstoned.extend(paths)
        return []

    repo = _RepoWithBlobs([(p, HEAD, b) for p, b in tree.items()])
    with (
        patch("server.code.app.index.gitrepo.show_file", new=show_file),
        patch("server.code.app.index.gitrepo.ls_tree_blobs", new=ls_tree_blobs),
        patch("server.code.app.index.ingest_pass._tombstone_gone", new=capture),
        patch(
            "server.embedding.embedder.get_embedder",
            new=lambda: type("E", (), {"model_name": "m"})(),
        ),
    ):
        await w._maybe_reconcile(repo, cfg, HEAD, ingest_budget.CodeIngestResult())

    detail = json.loads(repo.state["reconcile"]["detail"])
    assert tombstoned == ["excluded.py"], "retired, never healed at head"
    assert detail["dropped"] == 1 and detail["gone"] == 1
    assert detail["stale"] == 0 and detail["healed"] == 0, "the old worker's row is not kept"


class _Pass(_RepoWithBlobs):
    """The rows one ingest pass reads, and the paths it tombstones."""

    def __init__(self, rows3):
        super().__init__(rows3)
        self.tombstoned: list[str] = []

    async def live_paths_page(self, org, ns, after, limit):
        return sorted(r[0] for r in self.rows3 if r[0] > after)[:limit]

    async def get_state(self, org, ns, key):
        return ""

    async def retire(self, _repo, _cfg, _head, paths):
        self.tombstoned.extend(paths)
        self.rows3 = [r for r in self.rows3 if r[0] not in paths]
        return list(paths)  # one entry a path it tombstoned, as `_tombstone_gone` returns

    async def orphan_paths(self, org, ns, table, grace_s, limit):
        return []  # no facet row outlived its file

    async def oversize_leftover_paths(self, org, ns, model, prefix, grace_s, limit):
        return []


async def _one_pass(monkeypatch, repo, cfg, files):
    """`_steady_state`, the walk an ingest pass owes the entry, over a head that holds
    each indexed path at the blob its row records."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.settings import settings

    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", False)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)
    monkeypatch.setattr(settings, "code_registration_facts", False)
    tree = {p: b for p, _c, b in repo.rows3}

    async def show_file(git_dir, sha, path, **_kwargs):
        return files.get(path, b"")

    async def ls_tree_blobs(git_dir, sha):
        return dict(tree)

    async def no_backfill(*_a, **_k):
        return None, {}

    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.gitrepo.show_file", new=show_file),
        patch("server.code.app.index.gitrepo.ls_tree_blobs", new=ls_tree_blobs),
        patch("server.code.app.index.ingest_pass._tombstone_gone", new=repo.retire),
        patch("server.code.app.index.ingest_pass._backfill_missing", new=no_backfill),
    ):
        await w._steady_state(repo, cfg, HEAD, result)
    assert result.errors == []


@pytest.mark.asyncio
async def test_a_pass_retires_a_path_the_rules_refuse_with_reconciliation_disabled(monkeypatch):
    """An older worker indexed `excluded.py` under `.loomignore`, at head's blob. The
    branch's `.indexignore` refuses it, and with reconciliation off the pass still
    retires the row, without writing the reconcile's state."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    cfg = repo_config(org="o", namespace="pr-1", path_prefixes=("",), ignore_file=".indexignore")
    repo = _Pass([("excluded.py", HEAD, "b-ex"), ("kept.py", HEAD, "b-k")])

    await _one_pass(monkeypatch, repo, cfg, {".indexignore": b"excluded.py\n"})

    assert repo.tombstoned == ["excluded.py"]
    assert [r[0] for r in repo.rows3] == ["kept.py"]
    assert "reconcile" not in repo.state


@pytest.mark.parametrize("reconcile_enabled", [False, True])
@pytest.mark.asyncio
async def test_a_pass_keeps_a_generated_file_indexed_for_its_declarations(
    monkeypatch, reconcile_enabled
):
    """The built-in rules refuse a `.generated.` file's text, and ingest still writes its
    declarations, so neither the pass nor its reconcile may take the row for gone."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_reconcile_enabled", reconcile_enabled)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    monkeypatch.setattr(settings, "code_ingest_denylist_builtin", True)
    cfg = repo_config(org="o", namespace="n", path_prefixes=("",))
    repo = _Pass([("src/api.generated.ts", HEAD, "b-g"), ("vendor/x.py", HEAD, "b-v")])

    await _one_pass(monkeypatch, repo, cfg, {})

    assert repo.tombstoned == ["vendor/x.py"]
    assert [r[0] for r in repo.rows3] == ["src/api.generated.ts"]
    if reconcile_enabled:
        detail = json.loads(repo.state["reconcile"]["detail"])
        assert detail["dropped"] == 0 and detail["gone"] == 0


@pytest.mark.parametrize("unwritten", [False, True])
def test_a_heal_attests_only_to_the_tombstones_it_flushed(unwritten):
    repo = _Repo([])

    async def show_file(_git_dir, _sha, path, max_bytes=0):
        return None if path == "unread.py" else b"x = 1\n"

    async def ingest_file(reads, org, ns, *, path, **_kw):
        await reads.insert_rows(
            "code_files",
            [{"org": org, "namespace": ns, "path": path, "version": 7, "tombstoned_at": True}],
        )
        if unwritten:
            reads.unwritten["code_symbols"] = 1
        return _Moved()

    out = asyncio.run(
        heal(
            repo,
            _heal_cfg(),
            HEAD,
            ["a.py", "unread.py"],
            embedder=_Emb(),
            ingest_file=ingest_file,
            show_file=show_file,
            round_files=0,
        )
    )
    assert out.no_source_paths == ["unread.py"]
    assert out.errors == int(unwritten)
    expected = set() if unwritten else {RetiredRow("a.py", "code_files", "", "", "", 7)}
    assert repo.repair_done == expected


@pytest.mark.parametrize("dropped", ["", "c.bin"])
def test_a_round_whose_writes_were_dropped_records_no_refusal(dropped):
    """A refused file's retire may be among the writes its round dropped, so the backfill
    records none of that round's paths as refused and the next measure sends them again; the
    other rounds' refusals stand."""
    from server.code.app.index.reconcile import backfill_missing

    async def show_file(_git_dir, _sha, path, max_bytes=0):
        return b"\x00\x01"

    async def ingest_file(reads, org, ns, *, path, **_kw):
        if path == dropped:
            reads.unwritten["code_chunks"] = 1
        return SimpleNamespace(skipped=True, chunks_new=0, chunks_moved=0, symbols_moved=0)

    async def heal_fn(*args, **kw):
        return await heal(*args, **kw, ingest_file=ingest_file, show_file=show_file, round_files=1)

    healed, refused = asyncio.run(
        backfill_missing(
            _Repo([]),
            _heal_cfg(),
            HEAD,
            {"b.bin": "b1", "c.bin": "b2"},
            limit=2,
            embedder=_Emb(),
            heal_fn=heal_fn,
        )
    )
    assert healed is not None and (healed.rounds, healed.errors) == (2, int(bool(dropped)))
    assert refused == ({"b.bin": "b1"} if dropped else {"b.bin": "b1", "c.bin": "b2"})
