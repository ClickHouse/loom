"""Dependency frontiers survive failures and legacy extractor completion."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import ingest_pass
from server.code.app.index import rechunk_dependents as repair
from server.code.app.index.dependents import DependentsResult, reextract_paths
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.extract import extractor_stamp as es
from server.settings import settings
from tests.unit.test_code_extractor_stamp import CUR, _cfg, _Repo, _state


@pytest.fixture
def walk(monkeypatch: pytest.MonkeyPatch) -> Any:
    repo = _Repo(
        ["a.cpp", "b.cpp", "c.py"],
        _state("old", stages={**CUR, "symbol": "s0"}),
    )
    result = CodeIngestResult()
    definitions: list[list[str]] = []
    edges: list[list[str]] = []
    outcome = SimpleNamespace(errors=0, retries=[], failure=None, heal_errors=0)

    async def heal(_repo, _cfg, head, paths, **_kw):
        definitions.append(list(paths))
        await repo.set_state(
            "o", "n", "name_table", head, detail=json.dumps({"revision": len(definitions)})
        )
        return SimpleNamespace(
            files=len(paths), attempted=len(paths), errors=outcome.heal_errors, identical=0
        )

    async def reextract(_repo, _org, _ns, paths, **kw):
        assert kw["stop_after"] is None or isinstance(kw["stop_after"], float)
        edges.append(list(paths))
        if outcome.failure:
            raise outcome.failure
        return DependentsResult(
            reingested=len(paths), errors=outcome.errors, retry_paths=list(outcome.retries)
        )

    monkeypatch.setattr(es, "extractor_stamp", lambda: "new")
    monkeypatch.setattr(es, "stage_stamps", lambda: CUR)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr("server.code.app.index.reconcile.heal", heal)
    monkeypatch.setattr("server.code.app.index.dependents.reextract_paths", reextract)
    monkeypatch.setattr("server.code.app.index.denylist.load_denylist", lambda *_: _none())
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="fake")
    )

    async def step(head="head", budget=None):
        await ingest_pass._maybe_rechunk(repo, _cfg(), head, result, budget=budget)

    return SimpleNamespace(
        repo=repo, result=result, definitions=definitions, edges=edges, outcome=outcome, step=step
    )


async def _none():
    return None


@pytest.fixture
def partial_walk(walk, monkeypatch):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents
    from server.code.app.index.round_reads import RoundReads

    walk.repo.state = _state("new", {"completed": True}, stages=CUR)
    walk.now = 0.0
    walk.started = []
    walk.durable = []
    walk.fail_write = False

    async def insert_rows(table, rows):
        assert table == "code_edges"
        if walk.fail_write:
            raise RuntimeError("edge flush failed")
        walk.durable.extend(row["path"] for row in rows)

    async def ingest_file(reads, *_args, path, **_kw):
        walk.started.append(path)
        walk.now += 1
        await reads.insert_rows("code_edges", [{"path": path}])
        return SimpleNamespace()

    monkeypatch.setattr(walk.repo, "insert_rows", insert_rows, raising=False)
    monkeypatch.setattr(dependents, "reextract_paths", reextract_paths)
    monkeypatch.setattr(dependents, "time", SimpleNamespace(monotonic=lambda: walk.now))
    monkeypatch.setattr("server.code.app.index.gitrepo.show_file", AsyncMock(return_value=b"x"))
    monkeypatch.setattr("server.code.app.index.ingest.ingest_file", ingest_file)
    monkeypatch.setattr(RoundReads, "prefetch", AsyncMock())
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 3)
    monkeypatch.setattr(settings, "code_ingest_dependents_concurrency", 1)
    return walk


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("path_count", [2, 3])
async def test_partial_dependency_pages_resume_their_durable_prefix(
    partial_walk, monkeypatch, round_files, path_count
):
    walk = partial_walk
    walk.repo.paths = walk.repo.paths[:path_count]
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    for index, path in enumerate(walk.repo.paths):
        await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
        assert walk.started == walk.repo.paths[: index + 1]
        assert walk.durable == walk.started
        assert repair.read(walk.repo.state)["through"] == path
        assert bool(repair.read(walk.repo.state).get("completed")) == (index == path_count - 1)
        assert not walk.result.errors
    assert walk.repo.state["extractor_stamp"]["value"] == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
async def test_partial_dependency_page_advances_over_a_skipped_prefix(
    partial_walk, monkeypatch, round_files
):
    from unittest.mock import AsyncMock

    walk = partial_walk
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(
        "server.code.app.index.gitrepo.show_file",
        AsyncMock(side_effect=lambda _git, _head, path, **_kw: None if path == "a.cpp" else b"x"),
    )
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == walk.durable == ["b.cpp"]
    assert repair.read(walk.repo.state)["through"] == "b.cpp"
    assert not repair.read(walk.repo.state).get("completed")
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == walk.durable == ["b.cpp", "c.py"]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_partial_dependency_page_checkpoint_failure_replays_the_durable_prefix(
    partial_walk, monkeypatch
):
    walk = partial_walk
    original = walk.repo.set_state
    failed = False

    async def fail_progress(org, ns, key, value, detail=""):
        nonlocal failed
        if (
            key == repair.KEY
            and json.loads(detail or "{}").get("through") == "a.cpp"
            and not failed
        ):
            failed = True
            raise RuntimeError("progress write failed")
        await original(org, ns, key, value, detail)

    monkeypatch.setattr(walk.repo, "set_state", fail_progress)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.durable == ["a.cpp"]
    assert repair.read(walk.repo.state)["through"] == ""
    assert len(walk.result.errors) == 1
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.durable == ["a.cpp", "a.cpp"]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"


@pytest.mark.asyncio
async def test_partial_dependency_page_flush_failure_keeps_the_frontier(partial_walk, monkeypatch):
    walk = partial_walk
    monkeypatch.setattr(settings, "code_ingest_round_files", 2)
    walk.fail_write = True
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == ["a.cpp"] and not walk.durable
    assert repair.read(walk.repo.state)["through"] == ""
    assert not repair.read(walk.repo.state).get("completed")
    assert len(walk.result.errors) == 1
    walk.fail_write = False
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == ["a.cpp", "a.cpp"]
    assert walk.durable == ["a.cpp"]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"


@pytest.mark.asyncio
async def test_partial_dependency_page_revision_change_restarts_the_frontier(
    partial_walk, monkeypatch
):
    walk = partial_walk
    monkeypatch.setattr(settings, "code_ingest_round_files", 2)
    original = walk.repo.insert_rows

    async def changed_revision(table, rows):
        await original(table, rows)
        await walk.repo.set_state("o", "n", "name_table", "changed")

    monkeypatch.setattr(walk.repo, "insert_rows", changed_revision)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.durable == ["a.cpp"]
    assert repair.read(walk.repo.state)["through"] == ""
    assert not repair.read(walk.repo.state).get("completed")
    monkeypatch.setattr(walk.repo, "insert_rows", original)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == ["a.cpp", "a.cpp"]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"


@pytest.mark.asyncio
async def test_partial_dependency_page_does_not_advance_past_a_retry_hole(walk, monkeypatch):
    walk.repo.state = _state("new", {"completed": True}, stages=CUR)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 3)
    pages = []

    async def reextract(_repo, _org, _ns, paths, **_kw):
        pages.append(list(paths))
        if len(pages) == 1:
            return DependentsResult(reingested=2, retry_paths=["b.cpp"])
        return DependentsResult(reingested=len(paths))

    monkeypatch.setattr("server.code.app.index.dependents.reextract_paths", reextract)
    await walk.step()
    assert repair.read(walk.repo.state)["through"] == "a.cpp"
    assert not repair.read(walk.repo.state).get("completed")
    await walk.step()
    assert pages == [["a.cpp", "b.cpp", "c.py"], ["b.cpp", "c.py"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_definitions_finish_before_all_language_dependents_and_completion(walk):
    for _ in range(3):
        await walk.step()
    assert walk.definitions == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert walk.edges == [["a.cpp"]]
    assert walk.repo.state["extractor_stamp"]["value"] == "old"
    assert not repair.read(walk.repo.state).get("completed")
    for _ in range(2):
        await walk.step()
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert walk.repo.state["extractor_stamp"]["value"] == "new"
    assert repair.read(walk.repo.state)["completed"]
    before = len(walk.repo.writes)
    await walk.step()
    assert len(walk.repo.writes) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [True, False], ids=["returned-error", "flush-failure"])
async def test_failed_page_replays_without_advancing_or_completing(walk, returned):
    await walk.step()
    await walk.step()
    if returned:
        walk.outcome.errors = 1
    else:
        walk.outcome.failure = RuntimeError("flush failed")
    await walk.step()
    assert repair.read(walk.repo.state)["through"] == ""
    assert walk.repo.state["extractor_stamp"]["value"] == "old"
    assert len(walk.result.errors) == 1
    walk.outcome.errors, walk.outcome.failure = 0, None
    await walk.step()
    assert walk.edges == [["a.cpp"], ["a.cpp"]]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"
    assert len(walk.definitions) == 3


@pytest.mark.asyncio
async def test_cancelled_page_replays_after_restart(walk):
    await walk.step()
    await walk.step()
    walk.outcome.failure = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await walk.step()
    assert repair.read(walk.repo.state)["through"] == ""
    walk.outcome.failure = None
    await walk.step()
    assert walk.edges == [["a.cpp"], ["a.cpp"]]


@pytest.mark.asyncio
async def test_failed_progress_write_replays_the_already_written_dependency_page(walk, monkeypatch):
    await walk.step()
    await walk.step()
    original = walk.repo.set_state
    failed = False

    async def fail_progress(org, ns, key, value, detail=""):
        nonlocal failed
        data = json.loads(detail or "{}")
        if key == repair.KEY and data.get("through") == "a.cpp" and not failed:
            failed = True
            raise RuntimeError("progress write failed")
        await original(org, ns, key, value, detail)

    monkeypatch.setattr(walk.repo, "set_state", fail_progress)
    await walk.step()
    assert repair.read(walk.repo.state)["through"] == ""
    await walk.step()
    assert walk.edges == [["a.cpp"], ["a.cpp"]]
    assert len(walk.definitions) == 3


@pytest.mark.asyncio
async def test_budget_cut_keeps_the_frontier_and_resumes(walk):
    await walk.step()
    await walk.step()
    walk.outcome.retries = ["a.cpp"]
    budget = SimpleNamespace(stop_after=0.0)
    await walk.step(budget=budget)
    assert walk.result.partial
    assert repair.read(walk.repo.state)["through"] == ""
    walk.outcome.retries = []
    await walk.step()
    assert walk.edges == [["a.cpp"], ["a.cpp"]]


@pytest.mark.asyncio
async def test_failed_definition_page_stays_before_the_frontier(walk):
    walk.outcome.heal_errors = 1
    await walk.step()
    assert repair.read(walk.repo.state)["phase"] == "definitions"
    assert not walk.edges
    assert not json.loads(walk.repo.state["extractor_stamp"]["detail"]).get("through")
    walk.outcome.heal_errors = 0
    await walk.step()
    assert walk.definitions == [["a.cpp"], ["a.cpp"]]


@pytest.mark.asyncio
async def test_legacy_completion_cannot_erase_the_obligation(walk):
    await walk.step()
    # A legacy worker finishes its own definition walk and overwrites only its keys.
    walk.repo.state.update(_state("new", {"completed": True, "stages": ["symbol"]}, stages=CUR))
    for _ in range(3):
        await walk.step()
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert len(walk.definitions) == 1
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_old_target_writer_restarts_definitions_before_resuming_edges(walk):
    for _ in range(3):
        await walk.step()
    walk.repo.state.update(_state("old", {"completed": True}, stages={**CUR, "symbol": "s0"}))
    await walk.step()
    assert walk.definitions[-1] == ["a.cpp"]
    assert len(walk.definitions) == 4
    assert repair.read(walk.repo.state)["phase"] == "definitions"
    for _ in range(4):
        await walk.step()
    assert walk.definitions == [["a.cpp"], ["b.cpp"], ["c.py"]] * 2
    assert walk.edges == [["a.cpp"], ["a.cpp"], ["b.cpp"], ["c.py"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_dependency_page_resolves_against_repaired_header_not_the_primed_cache(
    walk, monkeypatch
):
    from server.code.app.index import ingest_headers
    from server.code.app.index.ingest_headers import _header_text, header_context
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
    from tests.unit.test_code_ctor_edges_header import _HEADER, W1, _ctor_edges, _pf
    from tests.unit.test_code_ctor_edges_header import _Repo as HeaderRepo

    header = "src/Processors/Holder.h"
    monkeypatch.setattr(ingest_headers, "_header_cache", {})
    headers = HeaderRepo({header: b"namespace DB { class Holder {}; }\n"})
    text, from_db = await _header_text(headers, "o", "n", header)
    assert text and from_db
    assert "widget_" not in text
    headers.files[header] = _HEADER
    resolved = {}

    async def reextract(*_args, **_kw):
        pf = _pf()
        hd = await header_context(headers, "o", "n", pf, pf.path, FileIngestStats(path=pf.path))
        edges, _ = extract_edges_and_misses(pf, {}, hd)
        resolved.update(_ctor_edges(edges))
        return DependentsResult(reingested=1)

    monkeypatch.setattr("server.code.app.index.dependents.reextract_paths", reextract)
    walk.repo.state = _state("new", {"completed": True}, stages=CUR)
    await walk.step()
    assert resolved[("DB::Holder::Holder", 13)] == (W1, 1.0)


@pytest.mark.asyncio
async def test_a_header_parse_timeout_does_not_cache_a_successful_absence(monkeypatch):
    from server.code.app.index import ingest_headers
    from server.code.app.index.ingest_stats import FileIngestStats
    from tests.unit.test_code_ctor_edges_header import _HEADER, _pf
    from tests.unit.test_code_ctor_edges_header import _Repo as HeaderRepo

    ingest_headers.forget_header("o", "n", "src/Processors/Holder.h")
    original = ingest_headers._add_header
    failed = False

    def timeout_once(*args):
        nonlocal failed
        if not failed:
            failed = True
            return 1.0, True
        return original(*args)

    monkeypatch.setattr(ingest_headers, "_add_header", timeout_once)
    headers = HeaderRepo({"src/Processors/Holder.h": _HEADER})
    pf = _pf()
    stats = FileIngestStats(path=pf.path)
    await ingest_headers.header_context(headers, "o", "n", pf, pf.path, stats)
    assert stats.error == "edges: ParseTimeout"
    retried = FileIngestStats(path=pf.path)
    hd = await ingest_headers.header_context(headers, "o", "n", pf, pf.path, retried)
    assert not retried.error
    assert hd and hd.fields_for("Holder")["widget_"].written == "Widget"


@pytest.mark.asyncio
async def test_completed_symbol_walk_without_a_receipt_gets_repaired(walk):
    walk.repo.state = _state("new", {"completed": True, "stages": ["symbol"]}, stages=CUR)
    for _ in range(3):
        await walk.step()
    assert not walk.definitions
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["head", "fixed-head-definition"])
async def test_changed_definitions_restart_the_dependency_walk(walk, change):
    for _ in range(3):
        await walk.step()
    if change == "fixed-head-definition":
        await walk.repo.set_state("o", "n", "name_table", "head", detail='{"revision": 9}')
    await walk.step(head="next" if change == "head" else "head")
    assert walk.edges == [["a.cpp"], ["a.cpp"]]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"


@pytest.mark.asyncio
async def test_target_change_restarts_definitions_and_the_edge_frontier(walk, monkeypatch):
    for _ in range(3):
        await walk.step()
    monkeypatch.setattr(es, "extractor_stamp", lambda: "next")
    monkeypatch.setattr(es, "stage_stamps", lambda: {**CUR, "symbol": "s2"})
    await walk.step()
    assert walk.definitions[-1] == ["a.cpp"]
    assert repair.read(walk.repo.state) == {"target": "next", "phase": "definitions", "through": ""}


@pytest.mark.asyncio
async def test_path_deletion_does_not_skip_a_remaining_dependent(walk):
    for _ in range(3):
        await walk.step()
    walk.repo.paths.remove("a.cpp")
    await walk.step()
    assert walk.edges[-1] == ["b.cpp"]


@pytest.mark.asyncio
async def test_cross_family_callers_join_a_scoped_definition_walk(walk):
    walk.repo.state["extractor_stamp"]["detail"] = json.dumps(
        {"target": "new", "stages": ["symbol"], "languages": ["cpp"]}
    )
    for _ in range(4):
        await walk.step()
    assert walk.definitions == [["a.cpp"], ["b.cpp"]]
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]


@pytest.mark.asyncio
async def test_migration_visits_more_paths_than_the_ordinary_pending_queue_can_hold(
    walk, monkeypatch
):
    walk.repo.paths = [f"{i:05}.cpp" for i in range(6001)]
    walk.repo.state = _state("new", {"completed": True}, stages=CUR)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1000)
    for _ in range(7):
        await walk.step()
    assert [p for page in walk.edges for p in page] == walk.repo.paths
    assert repair.read(walk.repo.state)["completed"]
    assert "dependents_pending" not in walk.repo.state


@pytest.mark.asyncio
async def test_coverage_readers_do_not_accept_a_legacy_stamp_with_pending_dependencies(
    walk, monkeypatch
):
    from server.code.app import path_guards
    from server.code.app.symbol import coverage

    walk.repo.state.update(_state("new", {"completed": True}, stages=CUR))
    walk.repo.state[repair.KEY] = {"detail": '{"target": "new", "phase": "edges"}'}
    walk.repo.state.pop(repair.KEY)
    assert await path_guards._guard_stage_converged(walk.repo, "o", "n")
    assert await coverage._ctor_edge_coverage(walk.repo, "o", "n") == (False, True)
    walk.repo.state[repair.KEY] = {"detail": '{"target": "new", "phase": "edges"}'}
    assert not await path_guards._guard_stage_converged(walk.repo, "o", "n")
    assert await coverage._ctor_edge_coverage(walk.repo, "o", "n") == (False, False)
    await repair.write(
        walk.repo,
        _cfg(),
        {
            "target": "new",
            "phase": "edges",
            "completed": True,
            "name_revision": repair.name_revision(walk.repo.state),
        },
    )
    assert await path_guards._guard_stage_converged(walk.repo, "o", "n")
    assert await coverage._ctor_edge_coverage(walk.repo, "o", "n") == (False, True)
    await walk.repo.set_state("o", "n", "name_table", "head", detail='{"revision": 99}')
    assert not await path_guards._guard_stage_converged(walk.repo, "o", "n")
    assert await coverage._ctor_edge_coverage(walk.repo, "o", "n") == (False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", ["frontier", "publication", "completion"])
async def test_a_late_definition_repair_reopens_a_completed_dependency_walk(
    walk, monkeypatch, interval
):
    for _ in range(4):
        await walk.step()
    original = walk.repo.set_state
    changed = False

    async def change_after_check(org, ns, key, value, detail=""):
        nonlocal changed
        data = json.loads(detail or "{}")
        trigger = (
            (interval == "frontier" and key == repair.KEY and data.get("through") == "c.py")
            or (interval == "publication" and key == "extractor_stamp" and data.get("completed"))
            or (interval == "completion" and key == repair.KEY and data.get("completed"))
        )
        if trigger and not changed:
            changed = True
            await original(org, ns, "name_table", "head", detail='{"revision": 99}')
        await original(org, ns, key, value, detail)

    monkeypatch.setattr(walk.repo, "set_state", change_after_check)
    await walk.step()
    assert changed
    assert repair.pending(walk.repo.state)
    for _ in range(3):
        await walk.step()
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]] * 2
    assert len(walk.definitions) == 3
    assert not repair.pending(walk.repo.state)
    assert repair.read(walk.repo.state)["name_revision"] == repair.name_revision(walk.repo.state)


def test_returned_heal_errors_are_not_terminal_parser_skips():
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.app.index.reconcile import HealResult

    result = HealResult()
    result.count(
        "bad.cpp", FileIngestStats(path="bad.cpp", skipped=True, error="parse: Error"), scoped=True
    )
    result.count("large.cpp", FileIngestStats(path="large.cpp", error="skipped: size"), scoped=True)
    assert result.errors == 1
    assert result.skipped_paths == []


@pytest.mark.asyncio
async def test_name_table_revisions_distinguish_repairs_in_the_same_second(walk, monkeypatch):
    from server.code.app.index import reconcile

    monkeypatch.setattr(reconcile.time, "time", lambda: 1.0)
    await reconcile.record_name_table(walk.repo, "o", "n", "head", by="heal", files=1, errors=0)
    before = repair.name_revision(walk.repo.state)
    await reconcile.record_name_table(walk.repo, "o", "n", "head", by="heal", files=1, errors=0)
    assert repair.name_revision(walk.repo.state) != before


@pytest.mark.asyncio
async def test_pending_receipt_survives_a_non_symbol_target_change(walk, monkeypatch):
    for _ in range(3):
        await walk.step()
    monkeypatch.setattr(es, "extractor_stamp", lambda: "next")
    monkeypatch.setattr(es, "stage_stamps", lambda: {**CUR, "chunk": "c2"})
    walk.repo.state.update(_state("next", {"completed": True}, stages={**CUR, "chunk": "c2"}))
    assert walk.repo.state["extractor_stamp"]["value"] == "next"
    assert repair.pending(walk.repo.state)
    for _ in range(3):
        await walk.step()
    assert not repair.pending(walk.repo.state)
    assert repair.read(walk.repo.state)["target"] == "next"
    assert walk.edges[-3:] == [["a.cpp"], ["b.cpp"], ["c.py"]]


@pytest.mark.asyncio
async def test_a_missing_symbol_stage_restarts_definitions_before_edges(walk):
    for _ in range(3):
        await walk.step()
    walk.repo.state.update(_state("new", {"completed": True}, stages=CUR))
    walk.repo.state.pop("extractor_stamp_symbol")
    await walk.step()
    assert walk.definitions == [["a.cpp"], ["b.cpp"], ["c.py"], ["a.cpp"]]
    assert walk.edges == [["a.cpp"]]
    assert repair.read(walk.repo.state)["phase"] == "definitions"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["chunk", "guard"])
@pytest.mark.parametrize("missing", [False, True], ids=["rolled-back", "missing"])
async def test_pending_edges_do_not_skip_an_outstanding_stage_heal(walk, stage, missing):
    for _ in range(3):
        await walk.step()
    walk.repo.state.update(_state("new", {"completed": True}, stages=CUR))
    if missing:
        walk.repo.state.pop(f"extractor_stamp_{stage}")
    else:
        walk.repo.state[f"extractor_stamp_{stage}"]["value"] = "stale"
    await walk.step()
    assert walk.definitions[-1] == ["a.cpp"]
    assert len(walk.definitions) == 4
    assert walk.edges == [["a.cpp"]]
    assert repair.read(walk.repo.state)["phase"] == "definitions"


def test_terminal_parser_verdicts_do_not_block_a_heal():
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.app.index.reconcile import HealResult

    result = HealResult()
    result.count(
        "bad.cpp",
        FileIngestStats(
            path="bad.cpp", skipped=True, error="parse: ParseTimeout", parse_terminal=True
        ),
        scoped=True,
    )
    assert result.errors == 0
    assert result.skipped_paths == ["bad.cpp"]
