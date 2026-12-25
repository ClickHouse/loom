"""A namespace's first full backfill implies the edges-only
second pass — indexing order otherwise leaves every call
to a later file unresolved with zero candidates. The pass is recorded as owed
before the first batch, so a run interrupted before it finishes leaves it to the
next run."""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

import pytest

from server.cli import code_backfill
from server.cli.code_backfill import edge_pass_owed
from server.code.domain.extract.bounded_parse import LockGaveUp, ParseTimeout, not_ran
from server.code.store.index.repair_evidence import RetiredRow, capture_written_rows
from tests.unit.code_fixtures import free_leases, repo_config


def _owed(**kw: Any) -> str:
    base: dict[str, Any] = {
        "explicit": False,
        "declined": False,
        "repair": False,
        "done_upto": "",
        "recorded": "",
        "side_by_side": False,
    }
    return edge_pass_owed(**{**base, **kw})


def test_first_full_backfill_implies_the_second_pass() -> None:
    assert _owed() == "first-backfill"


def test_a_resumed_run_or_a_repair_does_not_imply_it() -> None:
    assert not _owed(done_upto="412")
    assert not _owed(repair=True)


def test_a_resumed_run_runs_the_pass_an_earlier_run_owed() -> None:
    assert _owed(done_upto="412", recorded="first-backfill") == "first-backfill"


def test_the_flags_decide_when_given() -> None:
    assert _owed(explicit=True, repair=True, done_upto="9") == "requested"
    assert not _owed(declined=True, recorded="first-backfill")


def test_batches_written_side_by_side_owe_the_pass_whatever_the_flags_say() -> None:
    assert _owed(side_by_side=True, repair=True) == "workers"
    assert _owed(side_by_side=True, declined=True, done_upto="412") == "workers"
    # and a later run, with one process or the pass declined, still owes it
    assert _owed(declined=True, done_upto="412", recorded="workers") == "workers"


class _Interrupted(Exception):
    """The process went away in the middle of a pass."""


class _Store:
    """The namespace's state rows, kept across the runs of one test."""

    def __init__(self) -> None:
        self.state: dict[str, str] = {}
        self.details: dict[str, str] = {}  # a row's `detail`, by key
        self.live: list[str] = []  # the paths of the namespace's live files
        self.repair_evidence: set[RetiredRow] = set()

    def __call__(self) -> _Store:
        return self  # `CodeRepo()` in `_backfill`

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(
        self, org: str, ns: str, key: str, value: str, detail: str = "", **_k: Any
    ) -> None:
        self.state[key], self.details[key] = value, detail

    async def state_entries(
        self, pairs: list[tuple[str, str]], key: str
    ) -> dict[tuple[str, str], dict[str, str]]:
        if key not in self.state:
            return {}
        row = {"value": self.state[key], "detail": self.details.get(key, "")}
        return dict.fromkeys(pairs, row)

    async def set_repair_done(
        self, org: str, ns: str, head: str, evidence: set[RetiredRow]
    ) -> None:
        self.repair_evidence.update(evidence)

    async def file_identities(self, org: str, ns: str) -> list[tuple[str, str, str]]:
        return [(path, "", "") for path in self.live]

    async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
        return 10, 10  # every chunk embedded


@pytest.mark.asyncio
async def test_a_file_whose_edges_only_ingest_returned_an_error_counts_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ingest_file` returns a parse or extraction failure in its stats, not raised."""
    from server.code.app.index import ingest
    from server.code.app.index.ingest_stats import FileIngestStats

    async def ingest_file(*_a: Any, path: str, **_k: Any) -> FileIngestStats:
        return FileIngestStats(path=path, error="edges: name table read timed out")

    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    repo = _Store()
    run = code_backfill._Run(
        repo,
        repo_config(),
        argparse.Namespace(paths_file=""),
        "o",
        "n",
        "f" * 40,
        "model",
        None,
        None,
        asyncio.Semaphore(1),
    )
    await run.edge_one(argparse.Namespace(parsed={}), "a.py", b"x = 1")
    assert (run.edge_failed, run.edges["files"]) == (["a.py"], 0)


@pytest.mark.asyncio
async def test_a_parse_the_edges_only_ingest_declined_is_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed parse is skipped with its error in edges-only mode, as the index phase
    kept it: the file's live edges stay, and the run's exit code does not count it."""
    from server.code.app.index import ingest
    from server.code.app.index.ingest_stats import FileIngestStats

    async def ingest_file(*_a: Any, path: str, **_k: Any) -> FileIngestStats:
        return FileIngestStats(path=path, error="parse: grammar failed", skipped=True)

    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    repo = _Store()
    run = code_backfill._Run(
        repo,
        repo_config(),
        argparse.Namespace(paths_file=""),
        "o",
        "n",
        "f" * 40,
        "model",
        None,
        None,
        asyncio.Semaphore(1),
    )
    await run.edge_one(argparse.Namespace(parsed={}), "a.py", b"x = (")
    assert (run.edge_failed, run.edges["files"], run.edges["edges"]) == ([], 1, 0)


@pytest.mark.parametrize(
    ("error", "errors"),
    [
        pytest.param(lambda: ParseTimeout("no answer", ran=False), 1, id="timeout-not-ran"),
        pytest.param(lambda: LockGaveUp("the wait for the lock ran out"), 1, id="lock"),
        pytest.param(lambda: not_ran(RuntimeError("the parse process failed")), 1, id="not-ran"),
        pytest.param(lambda: ValueError("grammar failed"), 0, id="ran"),
        pytest.param(lambda: ParseTimeout("parse ran past 1 CPU seconds"), 0, id="timeout"),
    ],
)
@pytest.mark.asyncio
async def test_an_edges_only_parse_that_did_not_run_is_an_error(
    monkeypatch: pytest.MonkeyPatch, error: Any, errors: int
) -> None:
    """A parse that could not run may pass on a later run: the file counts as an error,
    so the run's exit code says its edges were not resolved. One that ran and failed,
    including one that ran past its limit, fails the same way again, and is skipped."""
    from server.code.app.index import ingest_parse

    def parse(path: str, source: bytes) -> Any:
        raise error()

    monkeypatch.setattr(ingest_parse, "_parser_for", lambda path, lang: parse)
    repo = _Store()
    run = code_backfill._Run(
        repo,
        repo_config(),
        argparse.Namespace(paths_file=""),
        "o",
        "n",
        "f" * 40,
        "model",
        None,
        None,
        asyncio.Semaphore(1),
    )
    await run.edge_one(argparse.Namespace(parsed={}), "a.py", b"x = 1\n")
    assert (len(run.edge_failed), run.edges["files"]) == (errors, 1 - errors)


@pytest.mark.parametrize(("timeouts", "errors"), [(1, 0), (2, 1)], ids=["once", "twice"])
@pytest.mark.asyncio
async def test_an_edge_batch_reads_a_timed_out_source_once_more(
    monkeypatch: pytest.MonkeyPatch, timeouts: int, errors: int
) -> None:
    """A source read that timed out is tried again in the same batch, as the worker's
    edge slice does, and counted only when it times out again."""
    from server.code.app.index import gitrepo
    from server.code.app.index import ingest as ing
    from server.code.app.index.ingest_stats import FileIngestStats

    reads: list[str] = []

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        reads.append(path)
        if path == "a.py" and reads.count(path) <= timeouts:
            raise gitrepo.GitTimedOut("git show timed out")
        return b"x = 1\n"

    async def ingest_file(*_a: Any, path: str, **_k: Any) -> FileIngestStats:
        return FileIngestStats(path=path)

    async def rounds(_repo: Any, _o: str, _n: str, paths: list[str], **kw: Any) -> None:
        found = dict([await kw["source"](p) for p in paths])
        for p, src in found.items():
            if src is not None:
                await kw["one"](argparse.Namespace(parsed={}), p, src)

    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    monkeypatch.setattr(code_backfill, "_backfill_batch_rounds", rounds)
    repo = _Store()
    run = code_backfill._Run(
        repo,
        repo_config(),
        argparse.Namespace(paths_file=""),
        "o",
        "n",
        "f" * 40,
        "model",
        None,
        None,
        asyncio.Semaphore(1),
    )
    assert await run.edge_batch(["a.py", "b.py"]) == ""
    assert sorted(reads) == ["a.py", "a.py", "b.py"]
    assert (run.edges["errors"], run.edges["files"]) == (errors, 2 - errors)


@pytest.mark.parametrize("held", ["", "model calls are held"])
@pytest.mark.asyncio
async def test_a_targeted_batch_attests_only_to_completed_tombstones(monkeypatch, held):
    repo = _Store()

    async def batch(_repo, org, ns, _paths, **_kw):
        capture_written_rows(
            "code_files",
            [{"org": org, "namespace": ns, "path": "a.py", "version": 7, "tombstoned_at": True}],
        )
        return held

    monkeypatch.setattr(code_backfill, "_held_batch", batch)
    run = code_backfill._Run(
        repo,
        repo_config(),
        argparse.Namespace(paths_file="paths"),
        "o",
        "n",
        "f" * 40,
        "model",
        None,
        None,
        asyncio.Semaphore(1),
    )
    assert await run.batch(["a.py", "unread.py"]) == held
    expected = set() if held else {RetiredRow("a.py", "code_files", "", "", "", 7)}
    assert repo.repair_evidence == expected


_BACKFILL_PATHS = code_backfill._backfill_paths  # before `_harness` stubs it


def _harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, paths: list[str]
) -> tuple[_Store, dict[str, Any]]:
    """`_backfill` on a stubbed store and checkout; `plan` says which batch or pass
    is interrupted, and records the batches and edge passes that ran."""
    from server.code.app.index import bootstrap, denylist
    from server.code.store import index

    store = _Store()
    plan: dict[str, Any] = {
        "fail_batch": None,
        "fail_edges": False,
        "edge_errors": 0,
        "unwritten": {},  # a batch's first path -> the rows its failed write left out
        "edge_unwritten": {},
        "batches": [],
        "edges": 0,
    }
    cfg = repo_config(org="acme", namespace="code-x", git_dir=str(tmp_path))

    async def _noop(*_a: object, **_k: object) -> None:
        return None

    async def _head(*_a: object) -> str:
        return "f" * 40

    async def _paths(
        _cfg: object, args: argparse.Namespace, _head: str
    ) -> tuple[list[str], list[str] | None]:
        return list(paths), None if getattr(args, "paths_file", "") else list(paths)

    async def _batch(_repo: Any, _org: str, _ns: str, chunk: list[str], **k: Any) -> str:
        if chunk[0] == plan["fail_batch"]:
            raise _Interrupted(chunk[0])
        plan["batches"].append(chunk[0])
        k["counters"]["files"] += len(chunk)
        code_backfill.count_unwritten(k["counters"], plan["unwritten"].get(chunk[0], {}))
        return ""

    async def _edges(*_a: object, **_k: object) -> dict[str, int]:
        if plan["fail_edges"]:
            raise _Interrupted("edge pass")
        plan["edges"] += 1
        counters = {"files": len(paths), "edges": 0, "errors": plan["edge_errors"]}
        code_backfill.count_unwritten(counters, plan["edge_unwritten"])
        return counters

    monkeypatch.setattr(index, "CodeRepo", store)
    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_backfill, "connect_code_plane", _noop)
    monkeypatch.setattr(code_backfill, "_backfill_head", _head)
    monkeypatch.setattr(code_backfill, "_backfill_paths", _paths)
    monkeypatch.setattr(code_backfill, "_held_batch", _batch)
    monkeypatch.setattr(code_backfill, "_second_edge_pass", _edges)
    monkeypatch.setattr(code_backfill, "_close_index", _noop)
    monkeypatch.setattr(denylist, "load_denylist", _noop)
    monkeypatch.setattr(bootstrap, "record_backfill_stamps", _noop)
    monkeypatch.setattr("sys.argv", ["loom", "code", "backfill", "--namespace", "code-x"])
    free_leases(monkeypatch)
    return store, plan


def _backfill(**kw: Any) -> int:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "code-x",
        "phase": "index",
        "embed": False,
        "paths_file": "",
        "limit": 0,
        "concurrency": 2,
        "workers": 1,
        "edges_second_pass": False,
        "no_edges_second_pass": False,
        "dialect_folder_pass": False,
        "embedding_model_suffix": "",
    }
    base.update(kw)
    return asyncio.run(code_backfill._backfill(argparse.Namespace(**base)))


_PATHS = [f"f{i}.py" for i in range(450)]  # one process cuts them every 113 files


def test_a_first_backfill_interrupted_in_its_index_phase_gets_its_edge_pass_on_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    plan["fail_batch"] = "f113.py"
    with pytest.raises(_Interrupted):
        _backfill()
    assert store.state["backfill_cursor:index"] == "113"
    plan["fail_batch"] = None
    assert _backfill() == 0  # resumed at 113
    assert plan["batches"] == ["f0.py", "f113.py", "f226.py", "f339.py"]
    assert plan["edges"] == 1
    assert store.state["backfill_edges_owed:index"] == ""
    assert store.state["git_head"] == "f" * 40


def test_a_rerun_after_an_interrupted_edge_pass_runs_the_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    plan["fail_edges"] = True
    with pytest.raises(_Interrupted):
        _backfill()
    assert store.state["backfill_cursor:index"] == str(len(_PATHS))
    assert "git_head" not in store.state
    plan["fail_edges"] = False
    assert _backfill() == 0  # no batch left, the pass still owed
    assert plan["edges"] == 1
    assert store.state["git_head"] == "f" * 40


def test_declining_the_pass_clears_what_an_earlier_run_owed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    plan["fail_batch"] = "f113.py"
    with pytest.raises(_Interrupted):
        _backfill()
    plan["fail_batch"] = None
    assert _backfill(no_edges_second_pass=True) == 0
    assert plan["edges"] == 0
    assert store.state["backfill_edges_owed:index"] == ""


def _sized_host(monkeypatch: pytest.MonkeyPatch, *, cpus: int = 8) -> list[int]:
    """A host of `cpus` CPUs with memory for eight workers. With eight CPUs it sizes a
    run of `_PATHS` that embeds nothing at four workers when the run names no count.
    Returns the count each run settled on, none of them started."""
    import contextlib

    from server.core import web_workers
    from server.settings import settings

    counts: list[int] = []

    def _workers_for(args: argparse.Namespace, *_a: object) -> Any:
        counts.append(args.workers)
        return contextlib.nullcontext(None)

    monkeypatch.setattr(web_workers, "default_workers", lambda *, free: 8)
    monkeypatch.setattr(web_workers, "cpu_limit", lambda: cpus)
    monkeypatch.setattr(settings, "code_backfill_workers", 0)
    monkeypatch.setattr(code_backfill, "_workers_for", _workers_for)
    return counts


@pytest.mark.parametrize(
    ("run", "cursor"),
    [
        ({"no_edges_second_pass": True}, ""),
        ({"paths_file": "repair.txt"}, ""),
        ({}, "113"),  # resumed, no pass recorded
    ],
    ids=["declined", "repair", "resumed"],
)
def test_a_run_sized_from_the_host_gains_no_edge_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, run: dict[str, Any], cursor: str
) -> None:
    """Workers write batches side by side, which owes the pass; one process does not."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    # a run of this build pins the commit its cursor counts
    store.state |= {"backfill_cursor:index": cursor, "backfill_head:index": "f" * 40}
    counts = _sized_host(monkeypatch)
    assert _backfill(workers=None, **run) == 0
    assert counts == [1] and plan["edges"] == 0
    assert not store.state.get("backfill_edges_owed:index")


def test_a_pass_recorded_by_a_sized_run_cannot_be_declined_by_the_next(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The interrupted run wrote batches side by side, so the pass is owed whatever the
    next run's flags say, and a run that runs the pass anyway is sized from the host."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    counts = _sized_host(monkeypatch)
    plan["fail_batch"] = "f29.py"  # four workers cut 450 files every 29
    with pytest.raises(_Interrupted):
        _backfill(workers=None)
    assert store.state["backfill_edges_owed:index"] == "workers"
    plan["fail_batch"] = None
    assert _backfill(workers=None, no_edges_second_pass=True) == 0
    assert counts == [4, 4] and plan["edges"] == 1
    assert store.state["backfill_edges_owed:index"] == ""


def test_a_pass_the_ingest_worker_took_on_still_cannot_be_declined(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The worker keeps the recorded reason beside its position; the run starts the pass
    over, so it drops the position before its first batch."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    store.state |= {
        "backfill_cursor:index": "113",
        "backfill_edges_owed:index": "workers:9:5:0:0:",
    }
    plan["fail_batch"] = _PATHS[226]  # the second batch of the resumed run
    with pytest.raises(_Interrupted):
        _backfill(workers=1, no_edges_second_pass=True)
    assert store.state["backfill_edges_owed:index"] == "workers"
    plan["fail_batch"] = None
    assert _backfill(workers=1, no_edges_second_pass=True) == 0
    assert plan["edges"] == 1 and store.state["backfill_edges_owed:index"] == ""


_ALL = ["f0.py", "f113.py", "f226.py", "f339.py"]


@pytest.mark.parametrize(
    ("contained", "watermark", "cursor", "commit", "at", "batches"),
    [
        (True, "", "450", "", "a", []),  # resumed at the worker's commit
        (False, "", "450", "", "f", _ALL),  # a force-push: over at the tip
        (True, "c" * 40, "450", "", "f", _ALL),  # a finished index left the pin and cursor
        (True, "", "", "", "f", _ALL),  # a sample run left the pin, with no cursor
        (True, "", "450", "f" * 40, "f", _ALL),  # `--commit` names another tree
    ],
)
def test_a_run_resumes_the_worker_s_first_index_at_its_pinned_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    contained: bool,
    watermark: str,
    cursor: str,
    commit: str,
    at: str,
    batches: list[str],
) -> None:
    """The worker's cursor counts the files of the commit it pinned: a run with no
    `--commit` indexes that commit while the branch contains it, so the commit walk
    later indexes what landed since. After a force-push, or on the commit a run was
    given, the index starts over; a pin that counts no file, or that a finished index
    left beside its watermark, is not read, and the cursor a finished index left counted
    the pinned tree's files, so the tip's files are all indexed again."""
    from server.code.app.index import gitrepo

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    pinned, tip = "a" * 40, "f" * 40
    store.state |= {"backfill_cursor:index": cursor, "backfill_head:index": pinned}
    if watermark:
        store.state["git_head"] = watermark
    seen: list[str] = []
    listed = code_backfill._backfill_paths

    async def _paths(cfg: Any, args: argparse.Namespace, head: str) -> Any:
        seen.append(head)
        return await listed(cfg, args, head)

    async def _contains(_dir: str, ancestor: str, head: str) -> bool:
        return contained and (ancestor, head) == (pinned, tip)

    monkeypatch.setattr(code_backfill, "_backfill_paths", _paths)
    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    assert _backfill(commit=commit) == 0
    assert seen == [at * 40] and store.state["git_head"] == at * 40
    assert store.state["backfill_head:index"] == ""
    assert plan["batches"] == batches


def test_a_run_indexes_the_tip_beside_a_first_index_stopped_after_its_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The worker wrote `git_head` at the pinned commit and stopped before it cleared the
    pin and the cursor; the tip changed the first file since. A replica behind the
    watermark would make the run resume the pinned commit, and the cursor, which counted
    the pinned tree, would skip every file of the tip. The run indexes the tip's files,
    the first one included, before it publishes the tip, and a run stopped on the way
    pins the tip, so the next run resumes its own cursor."""
    from server.code.app.index import gitrepo
    from server.core.ch import sequential_reads_active

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    pinned, tip = "a" * 40, "f" * 40
    store.state |= {
        "git_head": pinned,
        "backfill_head:index": pinned,
        "backfill_cursor:index": "450",
    }
    get_state = store.get_state

    async def lagging(org: str, ns: str, key: str) -> str:
        if key == "git_head" and not sequential_reads_active():
            return ""
        return await get_state(org, ns, key)

    async def _contains(_dir: str, ancestor: str, head: str) -> bool:
        return (ancestor, head) == (pinned, tip)

    indexed: list[tuple[str, str, str]] = []
    batch = code_backfill._held_batch

    async def _batch(repo: Any, org: str, ns: str, chunk: list[str], **k: Any) -> str:
        indexed.append((chunk[0], k["head"], store.state["git_head"]))
        return await batch(repo, org, ns, chunk, **k)

    store.get_state = lagging  # type: ignore[method-assign]
    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    monkeypatch.setattr(code_backfill, "_held_batch", _batch)
    plan["fail_batch"] = "f113.py"
    with pytest.raises(_Interrupted):
        _backfill()
    assert indexed[0] == ("f0.py", tip, pinned)  # read at the tip, before it is published
    assert store.state["backfill_head:index"] == tip
    assert store.state["backfill_cursor:index"] == "113"
    plan["fail_batch"] = None
    assert _backfill() == 0
    assert plan["batches"] == _ALL  # resumed at its own cursor, not started over
    assert store.state["git_head"] == tip


@pytest.mark.parametrize("before", ["", "e" * 40], ids=["first-index", "later-run"])
def test_a_run_indexes_the_tip_beside_a_full_run_stopped_after_its_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, before: str
) -> None:
    """A full run, the first or one beside an earlier watermark, wrote `git_head` and
    stopped before it cleared its cursor, which counted the pinned tree's files. The pin
    stays beside them until the cursor is gone, so the next run, at a tip with more
    files, drops both and indexes every file of the tip."""
    from server.code.app.index import bootstrap

    store, _plan = _harness(monkeypatch, tmp_path, _PATHS)
    if before:
        store.state["git_head"] = before
    pinned, tip = "a" * 40, "f" * 40
    grown = [*_PATHS, *(f"g{i}.py" for i in range(200))]
    run: dict[str, Any] = {"head": pinned, "paths": _PATHS}

    async def _head(*_a: object) -> str:
        return str(run["head"])

    async def _paths(_cfg: object, _args: object, _head: str) -> Any:
        return list(run["paths"]), list(run["paths"])

    indexed: list[str] = []
    batch = code_backfill._held_batch

    async def _batch(repo: Any, org: str, ns: str, chunk: list[str], **k: Any) -> str:
        indexed.extend(chunk)
        return await batch(repo, org, ns, chunk, **k)

    async def _stamps(*_a: object) -> None:
        if run["head"] == pinned:
            raise _Interrupted("stamps")

    monkeypatch.setattr(code_backfill, "_backfill_head", _head)
    monkeypatch.setattr(code_backfill, "_backfill_paths", _paths)
    monkeypatch.setattr(code_backfill, "_held_batch", _batch)
    monkeypatch.setattr(bootstrap, "record_backfill_stamps", _stamps)
    with pytest.raises(_Interrupted):
        _backfill()
    assert store.state["git_head"] == pinned
    assert store.state["backfill_cursor:index"] == str(len(_PATHS))
    assert store.state["backfill_head:index"] == pinned  # cleared only after the cursor
    run.update(head=tip, paths=grown)
    indexed.clear()
    assert _backfill() == 0
    assert sorted(indexed) == sorted(grown)
    assert store.state["git_head"] == tip
    assert store.state["backfill_head:index"] == ""
    assert store.state["backfill_cursor:index"] == ""


@pytest.mark.parametrize(
    ("rerun", "batches"),
    [("a" * 40, ["f226.py", "f339.py"]), ("f" * 40, _ALL)],
    ids=["same-commit", "another-commit"],
)
def test_a_later_full_run_stopped_in_its_index_resumes_only_on_its_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, rerun: str, batches: list[str]
) -> None:
    """A full run beside an earlier watermark pins its commit before its first batch, so
    its cursor names the tree it counted: a rerun at that commit resumes it, and a rerun
    at another commit drops it and indexes every file."""
    from server.code.app.index import gitrepo

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    store.state["git_head"] = "e" * 40
    run = {"head": "a" * 40}

    async def _head(*_a: object) -> str:
        return run["head"]

    async def _contains(*_a: object) -> bool:
        return False  # the pinned commit is not behind the earlier watermark

    monkeypatch.setattr(code_backfill, "_backfill_head", _head)
    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    plan["fail_batch"] = "f226.py"
    with pytest.raises(_Interrupted):
        _backfill()
    assert store.state["backfill_cursor:index"] == "226"
    assert store.state["backfill_head:index"] == "a" * 40
    assert store.state["git_head"] == "e" * 40
    plan.update(fail_batch=None, batches=[])
    run["head"] = rerun
    assert _backfill() == 0
    assert plan["batches"] == batches
    assert store.state["git_head"] == rerun
    assert store.state["backfill_head:index"] == ""
    assert store.state["backfill_cursor:index"] == ""


@pytest.mark.parametrize(
    ("watermark", "passed", "held", "code", "batches"),
    [
        ("c" * 40, True, True, 0, _ALL),
        ("f" * 40, None, True, 0, []),
        ("c" * 40, None, True, 1, None),
        ("c" * 40, None, False, 0, _ALL),
        ("c" * 40, "raise", True, 1, None),
        ("c" * 40, None, "raise", 1, None),
    ],
    ids=[
        "moved-on",
        "at-the-pin",
        "git-cannot-answer",
        "watermark-gone",
        "ancestry-git-error",
        "mirror-git-error",
    ],
)
def test_a_run_given_the_pin_beside_a_watermark_resumes_until_the_walk_passes_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
    watermark: str,
    passed: bool | str | None,
    held: bool | str,
    code: int,
    batches: list[str] | None,
) -> None:
    """A full run stopped in its cleanup left the pin and its total cursor, which counted
    the pinned tree's files: a run given the pinned commit resumes it at the end,
    publishes the commit and drops the pin and the cursor. Once the commit walk has moved
    the watermark past the pin, or a force-push dropped the watermark from the mirror,
    the cursor belongs to a finished run and the files added since are indexed, so the
    run indexes every file. A run git cannot answer for, or fails on, is refused and
    indexes nothing."""
    from server.code.app.index import gitrepo

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    pinned = "f" * 40  # the commit the run is given
    store.state |= {
        "git_head": watermark,
        "backfill_head:index": pinned,
        "backfill_cursor:index": "450",
    }

    async def _contains(_dir: str, ancestor: str, head: str) -> bool | None:
        assert (ancestor, head) == (pinned, watermark)
        if passed == "raise":
            raise gitrepo.GitTimedOut("merge-base timed out")
        return None if passed is None else bool(passed)

    async def _held(_dir: str, sha: str) -> bool:
        assert sha == watermark
        if held == "raise":
            raise gitrepo.GitError("cat-file failed")
        return bool(held)

    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    monkeypatch.setattr(gitrepo, "has_commit", _held)
    assert _backfill(commit=pinned) == code
    if batches is None:
        assert "backfill refused" in capsys.readouterr().err
        assert plan["batches"] == [] and store.state["git_head"] == watermark
        assert store.state["backfill_cursor:index"] == "450"
        assert store.state["backfill_head:index"] == pinned
        return
    assert plan["batches"] == batches
    assert store.state["backfill_head:index"] == ""
    assert store.state["backfill_cursor:index"] == ""
    assert store.state["git_head"] == pinned


def test_a_rerun_given_a_pin_the_walk_passed_resumes_its_own_reindex(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The run that drops a finished run's end cursor re-indexes the pin and writes its
    own cursor: a rerun given the pin after that run stopped resumes at that cursor."""
    from server.code.app.index import gitrepo

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    pinned, watermark = "f" * 40, "c" * 40
    store.state |= {
        "git_head": watermark,
        "backfill_head:index": pinned,
        "backfill_cursor:index": "450",
    }

    async def _contains(_dir: str, ancestor: str, head: str) -> bool:
        return (ancestor, head) == (pinned, watermark)

    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    plan["fail_batch"] = "f226.py"
    with pytest.raises(_Interrupted):
        _backfill(commit=pinned)
    assert store.state["backfill_cursor:index"] == "226"
    assert store.state["backfill_head:index"] == pinned
    plan.update(fail_batch=None, batches=[])
    assert _backfill(commit=pinned) == 0
    assert plan["batches"] == ["f226.py", "f339.py"]
    assert store.state["git_head"] == pinned
    assert store.state["backfill_cursor:index"] == ""


def test_a_rerun_given_a_pin_starts_over_once_the_walk_moved_the_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The stopped run re-indexed the pin behind one watermark. The walk has since moved
    the watermark and re-ingested files before the cursor at the newer commit: resuming
    would publish the pin with those files as the newer commit holds them."""
    from server.code.app.index import gitrepo

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    pinned, watermark, later = "f" * 40, "c" * 40, "d" * 40
    store.state |= {
        "git_head": watermark,
        "backfill_head:index": pinned,
        "backfill_cursor:index": "450",
    }

    async def _contains(_dir: str, ancestor: str, head: str) -> bool:
        return ancestor == pinned and head in (watermark, later)

    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    plan["fail_batch"] = "f226.py"
    with pytest.raises(_Interrupted):
        _backfill(commit=pinned)
    store.state["git_head"] = later  # the walk re-ingested f0.py at `later`
    plan.update(fail_batch=None, batches=[])
    assert _backfill(commit=pinned) == 0
    assert plan["batches"] == ["f0.py", "f113.py", "f226.py", "f339.py"]
    assert store.state["git_head"] == pinned


@pytest.mark.parametrize("fails", [False, True], ids=["listed", "listing-git-error"])
def test_a_rerun_given_a_pin_the_walk_passed_lists_the_tree_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    fails: bool,
) -> None:
    """The listing that sizes the pin's cursor is the one the run indexes: the commit is
    listed once, and the files the prefixes leave out are named once. A listing git
    fails on refuses the run."""
    from dataclasses import replace

    from server.code.app.index import gitrepo

    store, plan = _harness(monkeypatch, tmp_path, [])
    cfg = replace(code_backfill._repo_cfg(None), path_prefixes=("src/",))
    pinned, watermark = "f" * 40, "c" * 40
    store.state |= {
        "git_head": watermark,
        "backfill_head:index": pinned,
        "backfill_cursor:index": "450",
    }
    listings: list[str] = []

    async def _ls_tree(_dir: str, sha: str) -> list[str]:
        listings.append(sha)
        if fails:
            raise gitrepo.GitError("ls-tree failed")
        return ["src/a.py", "docs/b.md"]

    async def _contains(_dir: str, ancestor: str, head: str) -> bool:
        return (ancestor, head) == (pinned, watermark)

    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_backfill, "_backfill_paths", _BACKFILL_PATHS)
    monkeypatch.setattr(gitrepo, "ls_tree", _ls_tree)
    monkeypatch.setattr(gitrepo, "is_ancestor", _contains)
    assert _backfill(commit=pinned) == int(fails)
    assert listings == [pinned]
    if fails:
        assert "backfill refused: ls-tree failed" in capsys.readouterr().err
        assert plan["batches"] == [] and store.state["backfill_cursor:index"] == "450"
        return
    assert capsys.readouterr().out.count("prefixes leave 1 of 2 files") == 1
    assert plan["batches"] == ["src/a.py"]


def test_a_run_restarts_a_first_index_in_the_namespace_it_addresses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """An unconfigured namespace falls back to the first entry's config, which names
    another namespace: the pin and the cursor the run resets are its own."""
    from dataclasses import replace

    from server.code.app.index import bootstrap

    store, _plan = _harness(monkeypatch, tmp_path, _PATHS)
    cfg = code_backfill._repo_cfg(argparse.Namespace())
    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _a: replace(cfg, namespace="code-y"))
    store.state |= {"backfill_cursor:index": "450", "backfill_head:index": "a" * 40}
    addressed: list[tuple[str, str]] = []

    async def first_index_head(cfg: Any, _repo: Any, tip: str) -> str:
        addressed.append((cfg.org, cfg.namespace))
        return tip

    monkeypatch.setattr(bootstrap, "first_index_head", first_index_head)
    assert _backfill() == 0
    assert addressed == [("acme", "code-x")]


def test_a_run_git_cannot_place_the_pin_for_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git cannot tell whether the branch still contains the pinned commit: the run says
    so and exits 1, with no traceback and no file indexed."""
    from server.code.app.index import bootstrap

    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    store.state |= {"backfill_cursor:index": "450", "backfill_head:index": "a" * 40}

    async def first_index_head(*_a: Any) -> str:
        raise RuntimeError("cannot tell whether the branch still contains aaaaaaaaaaaa")

    monkeypatch.setattr(bootstrap, "first_index_head", first_index_head)
    assert _backfill() == 1
    assert "cannot tell whether the branch still contains" in capsys.readouterr().err
    assert plan["batches"] == [] and "git_head" not in store.state


def test_a_run_starts_over_a_first_index_an_older_build_left_unpinned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Its cursor counted the files of a tree no row names."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    store.state["backfill_cursor:index"] = "226"
    assert _backfill() == 0
    assert plan["batches"] == _ALL and store.state["git_head"] == "f" * 40


def test_a_first_index_the_run_leaves_unfinished_is_pinned_at_its_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The worker resumes the run's cursor at the commit whose files it counts."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    plan["fail_batch"] = "f113.py"
    with pytest.raises(_Interrupted):
        _backfill()
    assert store.state["backfill_head:index"] == "f" * 40
    plan["fail_batch"] = None
    assert _backfill() == 0
    assert store.state["backfill_head:index"] == ""


@pytest.mark.parametrize(
    ("cursor", "stage", "settled", "batches"),
    [
        ("450", "indexing", "ready", []),  # stopped in its edge pass, resumed here
        ("", "indexing", "ready", _ALL),  # re-pinned after a force-push, no file counted
        ("450", "error", "error", []),  # a stage the worker's index does not write
    ],
)
def test_a_run_that_finishes_the_worker_s_first_index_moves_its_stage_on(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    cursor: str,
    stage: str,
    settled: str,
    batches: list[str],
) -> None:
    """The run's first watermark ends the worker's first index at the commit it pinned,
    wherever its cursor stood: its `indexing` stage settles from the coverage, and a
    stage the worker's index does not write is left to its writer."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    store.state |= {
        "backfill_cursor:index": cursor,
        "backfill_head:index": "f" * 40,
        "backfill_edges_owed:index": "first-index:120:5:0:0:",
        "bootstrap_stage": stage,
    }
    assert _backfill() == 0
    assert plan["batches"] == batches and plan["edges"] == 1
    assert store.state["git_head"] == "f" * 40
    assert store.state["bootstrap_stage"] == settled


def test_a_sample_cut_in_its_edge_pass_leaves_a_cursor_a_full_run_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A full run takes headers first: a sample is cut from that order, so the file its
    cursor counts is the one the full run would have indexed first."""
    store, plan = _harness(monkeypatch, tmp_path, [])
    monkeypatch.setattr(code_backfill, "_backfill_paths", _BACKFILL_PATHS)

    async def _tree(*_a: object) -> tuple[list[str], list[str]]:
        return ["a.cpp", "z.h"], ["a.cpp", "z.h"]

    monkeypatch.setattr(code_backfill, "_tree_paths_with_coverage", _tree)
    plan["fail_edges"] = True
    with pytest.raises(_Interrupted):
        _backfill(limit=1)
    assert store.state["backfill_cursor:index"] == "1"
    plan["fail_edges"] = False
    assert _backfill() == 0
    assert plan["batches"] == ["z.h", "a.cpp"]
    assert store.state["git_head"] == "f" * 40


def test_a_full_run_after_a_completed_sample_moves_the_worker_s_stage_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A sample that completes clears the cursor, and writes no watermark: the full run
    after it still ends the worker's first index, which its stage alone shows."""
    store, plan = _harness(monkeypatch, tmp_path, [])
    monkeypatch.setattr(code_backfill, "_backfill_paths", _BACKFILL_PATHS)

    async def _tree(*_a: object) -> tuple[list[str], list[str]]:
        return ["a.cpp", "z.h"], ["a.cpp", "z.h"]

    monkeypatch.setattr(code_backfill, "_tree_paths_with_coverage", _tree)
    store.state |= {
        "backfill_cursor:index": "1",
        "backfill_head:index": "f" * 40,
        "backfill_edges_owed:index": "first-index",
        "bootstrap_stage": "indexing",
    }
    assert _backfill(limit=1) == 0
    assert store.state["backfill_cursor:index"] == "" and "git_head" not in store.state
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state["bootstrap_stage"] == "ready"


@pytest.mark.parametrize("declined", [False, True], ids=["own-pass", "declined"])
def test_a_sample_keeps_the_whole_tree_s_edge_pass_owed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, declined: bool
) -> None:
    """A sample resolves its own files' edges only, or none when it declines its pass.
    Stopped before it clears its cursor, it leaves the worker's cursor at the end of the
    tree: the full run after it indexes nothing, so the owed pass is what still resolves
    the other files."""
    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    store.state |= {
        "backfill_cursor:index": "2",
        "backfill_head:index": "f" * 40,
        "backfill_edges_owed:index": "first-index",
        "bootstrap_stage": "indexing",
    }
    set_state = store.set_state

    async def stops_at_the_cursor(org: str, ns: str, key: str, value: str, **k: Any) -> None:
        if key == "backfill_cursor:index" and not value:
            raise _Interrupted("cursor")
        await set_state(org, ns, key, value, **k)

    store.set_state = stops_at_the_cursor  # type: ignore[method-assign]
    with pytest.raises(_Interrupted):
        _backfill(limit=1, no_edges_second_pass=declined)
    assert store.state["backfill_edges_owed:index"] == "first-index"
    store.set_state = set_state  # type: ignore[method-assign]
    passes = plan["edges"]
    assert _backfill() == 0
    assert plan["batches"] == [] and plan["edges"] == passes + 1
    assert store.state["git_head"] == "f" * 40


def test_a_run_reads_the_cursor_a_force_push_reset_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The worker started the first index over at the tip; a replica that has not seen
    the reset still holds the old cursor, which would skip every file of the new tree."""
    from server.core.ch import sequential_reads_active

    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    store.state |= {
        "backfill_cursor:index": "",
        "backfill_head:index": "f" * 40,
        "backfill_edges_owed:index": "first-index",
    }
    get_state = store.get_state

    async def lagging(org: str, ns: str, key: str) -> str:
        if key == "backfill_cursor:index" and not sequential_reads_active():
            return "2"
        return await get_state(org, ns, key)

    store.get_state = lagging  # type: ignore[method-assign]
    assert _backfill() == 0
    assert plan["batches"] == ["a.py"]
    assert store.state["git_head"] == "f" * 40


def test_a_file_that_fails_in_the_edge_pass_does_not_keep_the_pass_owed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A file whose edges-only ingest raises is counted as an error, inside what a run
    of this size may fail. A pass that ran to its end with it is done, whatever raised:
    one that always fails would otherwise keep the pass owed by every later run. So
    the next run can decline the pass and stay in one process."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    counts = _sized_host(monkeypatch)
    plan["edge_errors"] = 1
    assert _backfill(workers=None) == 0  # batches written side by side: owed "workers"
    assert plan["edges"] == 1
    assert store.state["backfill_edges_owed:index"] == ""
    assert _backfill(workers=None, no_edges_second_pass=True) == 0
    assert counts == [4, 1] and plan["edges"] == 1
    assert store.state["backfill_edges_owed:index"] == ""


@pytest.mark.parametrize(
    "run",
    [{}, {"paths_file": "repair.txt", "edges_second_pass": True}],
    ids=["first-backfill", "repair-with-the-pass"],
)
def test_a_run_that_runs_the_edge_pass_anyway_is_sized_from_the_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, run: dict[str, Any]
) -> None:
    _store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    counts = _sized_host(monkeypatch)
    assert _backfill(workers=None, **run) == 0
    assert counts == [4] and plan["edges"] == 1


def test_a_worker_count_the_operator_set_still_owes_the_pass_the_run_declined(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from server.settings import settings

    _store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    counts = _sized_host(monkeypatch)
    assert _backfill(workers=4, no_edges_second_pass=True) == 0
    monkeypatch.setattr(settings, "code_backfill_workers", 2)
    assert _backfill(workers=None, no_edges_second_pass=True) == 0
    assert counts == [4, 2] and plan["edges"] == 2


_REPORT = f"backfill at {'f' * 12}: failed writes left up to "
_RERUN = "re-run to write them (rows already in the index are kept): "
_COMMAND = "loom code backfill --namespace code-x"


def test_a_failed_index_write_stops_the_run_at_its_batch_and_names_the_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The failed write raised inside a stage that logs it, so no file counts as an
    error; the rows it dropped are the only record. The next batch's write would fail
    too, and that batch never starts."""
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    plan["unwritten"] = {
        "f113.py": {"code_edges": 5, "code_files": 2},
        "f226.py": {"code_edges": 9},
    }
    assert _backfill() == 1
    assert plan["batches"] == ["f0.py", "f113.py"] and plan["edges"] == 0
    assert capsys.readouterr().err.splitlines() == [
        "backfill stopped at 113/450: a write failed",
        _REPORT + "7 rows out of the index (index phase: code_edges 5, code_files 2)",
        _RERUN + _COMMAND,
    ]
    # the run ends as a held one does: no watermark, the cursor before that batch
    assert "git_head" not in store.state
    assert store.state["backfill_cursor:index"] == "113"
    plan["unwritten"] = {}
    assert _backfill() == 0
    assert plan["batches"] == ["f0.py", "f113.py", "f113.py", "f226.py", "f339.py"]
    assert plan["edges"] == 1
    assert store.state["git_head"] == "f" * 40
    assert capsys.readouterr().err == ""


def test_a_failed_edge_pass_write_stops_the_run_and_leaves_the_pass_owed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    plan["edge_unwritten"] = {"code_edges": 3}
    assert _backfill() == 1
    assert capsys.readouterr().err.splitlines() == [
        _REPORT + "3 rows out of the index (second edge pass: code_edges 3)",
        _RERUN + _COMMAND,
    ]
    # no watermark; the index phase is written, so the re-run starts at the pass
    assert "git_head" not in store.state
    assert store.state["backfill_cursor:index"] == "450"
    assert store.state["backfill_edges_owed:index"] == "first-backfill"
    plan["edge_unwritten"] = {}
    assert _backfill() == 0
    assert plan["batches"] == ["f0.py", "f113.py", "f226.py", "f339.py"] and plan["edges"] == 2
    assert store.state["backfill_edges_owed:index"] == ""
    assert store.state["git_head"] == "f" * 40


def test_rows_a_failed_write_left_out_fail_the_recorded_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run's `loom.worker_status` row when no file failed and a write did."""
    from server.workers import status_store

    recorded: dict[str, Any] = {}

    async def _record(worker: str, **row: Any) -> None:
        recorded.update(row, worker=worker)

    async def _noop(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(status_store, "record_manual_pass", _record)
    monkeypatch.setattr(code_backfill, "_compact_after_bulk", _noop)
    monkeypatch.setattr(code_backfill, "_republish_counts", _noop)
    counters = code_backfill.index_counters() | {"files": 200}
    code_backfill.count_unwritten(counters, {"code_edges": 5, "code_files": 2})
    asyncio.run(
        code_backfill._close_index(None, counters, "acme", "code-x", "m", 0.0, "f" * 40, "backfill")
    )
    # the row as it is written: 200 files done, 7 rows left out, so not `ok`
    assert (recorded["worker"], recorded["namespace"]) == ("code_ingest", "code-x")
    assert (recorded["items_done"], recorded["partial_failures"]) == (200, 7)
    assert recorded["status"] == "partial"
