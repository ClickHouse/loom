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


@pytest.mark.parametrize("chained", [False, True])
def test_definition_rewind_replays_earlier_collision_owners(chained):
    paths = ["a.cpp", "b.cpp", "c.cpp", "d.cpp"]
    detail = {
        "phase": "edges",
        "completed": True,
        "definition_versions": dict.fromkeys(paths, 1),
        "definition_through": paths[-1],
        "definition_outputs": {"last": ["d.cpp", "digest", "1"]},
        "definition_origins": {"last": "b.cpp"},
        "through": "c.cpp",
    }
    if chained:
        detail["definition_outputs"]["earlier"] = ["c.cpp", "digest", "1"]
        detail["definition_origins"]["earlier"] = "a.cpp"
    repair._rewind_to(detail, paths, "d.cpp")
    assert detail["definition_through"] == ("" if chained else "a.cpp")
    assert detail["definition_versions"] == ({} if chained else {"a.cpp": 1})
    assert detail["definition_outputs"] == {}
    assert detail["definition_origins"] == {}
    assert detail["phase"] == "definitions" and not detail["completed"]
    assert detail["through"] == ""


@pytest.fixture
def walk(monkeypatch: pytest.MonkeyPatch) -> Any:
    from unittest.mock import AsyncMock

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
        "server.code.app.index.gitrepo.blob_ids_at",
        AsyncMock(side_effect=lambda _g, shas, paths: {s: {} for s in shas}),
    )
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


def _edge_receipt(repo, target="new"):
    """Start edge-only tests after the definition inventory has been checkpointed."""
    repo.state[repair.KEY] = {
        "value": target,
        "detail": json.dumps(
            {
                "target": target,
                "phase": "edges",
                "through": "",
                "definition_versions": dict.fromkeys(repo.paths, 1),
                "definition_outputs": {},
                "definition_through": max(repo.paths, default=""),
                "definition_languages": list(es.LANGUAGE_FAMILIES),
                "definition_stages": ["symbol"],
            }
        ),
    }


@pytest.mark.asyncio
async def test_stable_large_sweep_scans_definitions_twice(walk, monkeypatch):
    from unittest.mock import AsyncMock

    walk.repo.paths = [f"{i:05}.cpp" for i in range(40000)]
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 200)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    digest = AsyncMock(wraps=walk.repo.symbol_resolution_revision)
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
    monkeypatch.setattr(
        walk.repo, "symbol_corpus_revision", AsyncMock(return_value=1), raising=False
    )
    detail = {"target": "new", "phase": "edges", "through": ""}
    for page in range(200):
        # Deserialize each page to exercise durable reuse after a worker restart.
        if page:
            detail = repair.read(walk.repo.state)
        finished = await repair.repair(walk.repo, _cfg(), "head", detail, walk.result, None)
        assert finished is (page == 199)
    assert digest.await_count == 2
    assert detail["through"] == walk.repo.paths[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("symbol_revision", None),
        ("symbol_corpus_revision", None),
        ("symbol_corpus_revision", "1"),
        ("symbol_corpus_revision", True),
        ("symbol_corpus_revision", -1),
        ("symbol_checked_at", None),
        ("symbol_checked_at", "100"),
        ("symbol_checked_at", float("nan")),
        ("symbol_checked_at", float("inf")),
        ("symbol_checked_at", 101),
        ("symbol_checked_at", 89),
    ],
)
async def test_invalid_symbol_tuple_requires_full_validation(walk, monkeypatch, field, value):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    detail = dict(symbol_revision="symbols", symbol_corpus_revision=1, symbol_checked_at=100)
    detail[field] = value
    before = dict(detail)
    digest = AsyncMock(return_value="symbols")
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
    monkeypatch.setattr(walk.repo, "symbol_corpus_revision", AsyncMock(return_value=1))
    checked = await repair.validated_symbols(walk.repo, _cfg(), detail)
    assert digest.await_count == 1
    assert checked == dict(
        symbol_revision="symbols", symbol_corpus_revision=1, symbol_checked_at=100
    )
    assert detail == before


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["hint", "digest", "interleaved", "empty", "unwritten"])
async def test_failed_symbol_validation_never_adopts_later_hint(walk, monkeypatch, failure):
    from unittest.mock import AsyncMock

    hint = AsyncMock(return_value=2)
    digest = AsyncMock(return_value="changed")
    if failure == "hint":
        hint.side_effect = RuntimeError("hint unavailable")
    elif failure == "digest":
        digest.side_effect = RuntimeError("digest unavailable")
    elif failure == "interleaved":
        hint.side_effect = [2, 3]
    elif failure == "empty":
        digest.return_value = None
    else:
        walk.repo.unwritten = {"code_symbols": 1}
    monkeypatch.setattr(walk.repo, "symbol_corpus_revision", hint)
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
    detail = dict(symbol_revision="symbols", symbol_corpus_revision=1, symbol_checked_at=100)
    before = dict(detail)
    with pytest.raises(RuntimeError):
        await repair.validated_symbols(walk.repo, _cfg(), detail)
    assert detail == before


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic", [False, True], ids=["editorial", "definition"])
async def test_symbol_only_publication_revalidates_completed_receipt(walk, monkeypatch, semantic):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    for _ in range(6):
        await walk.step()
    before = repair.read(walk.repo.state)
    digest = AsyncMock(return_value="changed" if semantic else "symbols")
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
    monkeypatch.setattr(walk.repo, "symbol_corpus_revision", AsyncMock(return_value=1))
    await walk.step()
    saved = repair.read(walk.repo.state)
    assert not walk.result.errors
    assert saved["completed"] is (not semantic)
    assert saved["symbol_corpus_revision"] == 1
    assert saved["through"] == ("a.cpp" if semantic else before["through"])
    assert digest.await_count == 1


@pytest.mark.asyncio
async def test_final_scan_rejects_a_change_without_counter_notification(walk, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    for _ in range(4):
        await walk.step()
    baseline = repair.read(walk.repo.state)
    digest = AsyncMock(return_value="changed")
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
    await walk.step()
    saved = repair.read(walk.repo.state)
    assert digest.await_count == 1
    assert not saved.get("completed") and saved["through"] == ""
    assert saved["symbol_revision"] == baseline["symbol_revision"]
    await walk.step()
    assert repair.read(walk.repo.state)["symbol_revision"] == "changed"


@pytest.mark.asyncio
async def test_suffix_deletion_still_requires_after_work_final_symbol_scan(walk, monkeypatch):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    for _ in range(3):
        await walk.step()
    original = dependents.reextract_paths
    digest = AsyncMock(return_value="changed")

    async def delete_suffix(*args, **kwargs):
        result = await original(*args, **kwargs)
        walk.repo.paths.remove("c.py")
        monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
        return result

    monkeypatch.setattr(dependents, "reextract_paths", delete_suffix)
    await walk.step()
    assert digest.await_count == 1
    detail = repair.read(walk.repo.state)
    assert not detail.get("completed") and detail["through"] == ""
    assert detail["symbol_revision"] == "symbols"


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic", [False, True], ids=["editorial", "definition"])
async def test_after_page_publication_compares_against_before_page_digest(
    walk, monkeypatch, semantic
):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    for _ in range(3):
        await walk.step()
    original = dependents.reextract_paths
    digest = AsyncMock(return_value="changed" if semantic else "symbols")

    async def publish(*args, **kwargs):
        result = await original(*args, **kwargs)
        monkeypatch.setattr(walk.repo, "symbol_corpus_revision", AsyncMock(return_value=1))
        monkeypatch.setattr(walk.repo, "symbol_resolution_revision", digest)
        return result

    monkeypatch.setattr(dependents, "reextract_paths", publish)
    await walk.step()
    detail = repair.read(walk.repo.state)
    assert digest.await_count == 1
    assert detail["through"] == ""
    assert detail["symbol_revision"] == "symbols"
    assert detail["symbol_corpus_revision"] == 0


@pytest.mark.asyncio
async def test_definition_restore_during_page_replays_the_frontier(walk, monkeypatch):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    for _ in range(3):
        await walk.step()
    original = dependents.reextract_paths

    async def restore(*args, **kwargs):
        result = await original(*args, **kwargs)
        monkeypatch.setattr(walk.repo, "symbol_corpus_revision", AsyncMock(return_value=2))
        return result

    monkeypatch.setattr(dependents, "reextract_paths", restore)
    await walk.step()
    detail = repair.read(walk.repo.state)
    assert detail["through"] == ""
    assert not detail["completed"]
    assert detail["symbol_revision"] == "symbols"
    assert detail["symbol_corpus_revision"] == 0
    monkeypatch.setattr(dependents, "reextract_paths", original)
    for _ in range(3):
        await walk.step()
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["a.cpp"], ["b.cpp"], ["c.py"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("failure", ["hint", "digest"])
async def test_failed_page_validation_retains_prefix_and_retries_work(
    walk, monkeypatch, phase, failure
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 100))
    for _ in range(3):
        await walk.step()
    hint = RuntimeError("hint unavailable") if failure == "hint" else 1
    values = [hint] if phase == "before" else [0, hint]
    monkeypatch.setattr(walk.repo, "symbol_corpus_revision", AsyncMock(side_effect=values))
    if failure == "digest":
        monkeypatch.setattr(
            walk.repo,
            "symbol_resolution_revision",
            AsyncMock(side_effect=RuntimeError("digest unavailable")),
        )
    await walk.step()
    detail = repair.read(walk.repo.state)
    assert walk.result.errors
    assert detail["through"] == "a.cpp" and not detail.get("completed")
    monkeypatch.setattr(walk.repo, "symbol_corpus_revision", AsyncMock(return_value=0))
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", AsyncMock(return_value="symbols"))
    await walk.step()
    assert repair.read(walk.repo.state)["through"] == "b.cpp"
    assert walk.edges == (
        [["a.cpp"], ["b.cpp"]]
        if phase == "before"
        else [
            ["a.cpp"],
            ["b.cpp"],
            ["b.cpp"],
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path_count,page_size", [(3, 1), (600, 200)])
async def test_git_metadata_is_sampled_once_per_path_and_pin(
    walk, monkeypatch, path_count, page_size
):
    from unittest.mock import AsyncMock

    walk.repo.paths = [f"{i:05}.cpp" for i in range(path_count)]
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", page_size)
    reader = AsyncMock(side_effect=lambda _g, shas, paths: {s: {} for s in shas})
    monkeypatch.setattr("server.code.app.index.gitrepo.blob_ids_at", reader)
    for _ in range(6):
        await walk.step()
    requests = [call.args[2] for call in reader.await_args_list]
    assert requests == [
        set(walk.repo.paths[i : i + page_size]) for i in range(0, path_count, page_size)
    ]
    assert repair.read(walk.repo.state)["input_blobs"] == dict.fromkeys(walk.repo.paths)
    await walk.step(head="next-head")
    assert reader.await_args_list[-1].args[2] == set(walk.repo.paths)
    assert reader.await_count == 4


@pytest.mark.asyncio
async def test_git_metadata_survives_restart_and_samples_missing_map_keys(walk, monkeypatch):
    from unittest.mock import AsyncMock

    reader = AsyncMock(side_effect=lambda _g, shas, paths: {s: {} for s in shas})
    monkeypatch.setattr("server.code.app.index.gitrepo.blob_ids_at", reader)
    for _ in range(3):
        await walk.step()
    detail = repair.read(walk.repo.state)
    assert detail["through"] == "a.cpp"
    detail["input_blobs"].pop("a.cpp")
    await repair.write(walk.repo, _cfg(), detail)
    await walk.step()
    assert [c.args[2] for c in reader.await_args_list] == [{"a.cpp"}, {"a.cpp"}, {"b.cpp"}]
    assert repair.read(walk.repo.state)["input_blobs"] == {"a.cpp": None, "b.cpp": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unavailable", "short"])
async def test_failed_metadata_sample_keeps_durable_progress(walk, monkeypatch, failure):
    from unittest.mock import AsyncMock

    from server.code.app.index.gitrepo import GitError

    for _ in range(4):
        await walk.step()
    before = repair.read(walk.repo.state)
    error = GitError("git unavailable" if failure == "unavailable" else "answered 0 of 1 names")
    monkeypatch.setattr("server.code.app.index.gitrepo.blob_ids_at", AsyncMock(side_effect=error))
    await walk.step()
    assert walk.result.errors
    after = repair.read(walk.repo.state)
    assert after["through"] == before["through"]
    assert after["input_blobs"] == before["input_blobs"]
    assert after["input_head"] == before["input_head"]


@pytest.mark.asyncio
@pytest.mark.parametrize("git_dir,head", [("", "head"), ("/mirror", "")])
async def test_unsampled_git_inputs_do_not_become_verified_absences(monkeypatch, git_dir, head):
    from unittest.mock import AsyncMock

    reader = AsyncMock()
    monkeypatch.setattr("server.code.app.index.gitrepo.blob_ids_at", reader)
    detail = {"input_blobs": {"a.cpp": None}, "input_head": head}
    assert (
        await repair.sampled_blobs(SimpleNamespace(git_dir=git_dir), head, {"a.cpp"}, detail) == {}
    )
    assert "input_blobs" not in detail
    reader.assert_not_awaited()


def test_clearing_resolution_inputs_clears_git_metadata():
    detail = {"input_blobs": {"a.cpp": None}, "input_head": "head"}
    repair.clear_inputs(detail)
    assert "input_blobs" not in detail and "input_head" not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("converged", [False, True], ids=["upgrade", "converged"])
@pytest.mark.parametrize("change", ["file", "symbol", "hierarchy"])
async def test_unused_language_upgrade_keeps_completed_receipt_reachable(
    walk, monkeypatch, converged, change
):
    from unittest.mock import AsyncMock

    clock = SimpleNamespace(value=100)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.value))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    for _ in range(6):
        await walk.step()
    assert repair.read(walk.repo.state)["completed"]
    langs = {lang: f"{lang}-old" for lang in es.LANGUAGE_FAMILIES}
    for lang, stamp in langs.items():
        await walk.repo.set_state("o", "n", f"extractor_stamp_lang_{lang}", stamp)
    stages = {**CUR, "edge": "e2", "chunk": "c2", "guard": "g2"}
    monkeypatch.setattr(es, "extractor_stamp", lambda: "next")
    monkeypatch.setattr(es, "stage_stamps", lambda: stages)
    monkeypatch.setattr(es, "language_stamps", lambda: {**langs, "typescript": "ts-next"})
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 10)
    if converged:
        walk.repo.state.update(_state("next", {"completed": True}, stages=stages))
    walk.definitions.clear()
    walk.edges.clear()
    clock.value = 101
    await walk.step()
    detail = repair.read(walk.repo.state)
    assert detail["target"] == "next" and detail["completed"]
    assert not walk.definitions
    assert walk.edges == [["a.cpp", "b.cpp", "c.py"]]
    walk.edges.clear()
    if change == "file":
        walk.repo.paths.append("d.cpp")
    else:
        monkeypatch.setattr(
            walk.repo, f"{change}_resolution_revision", AsyncMock(return_value="changed")
        )
    clock.value = 1000
    for _ in range(3):
        await walk.step()
    assert not walk.result.errors
    assert walk.edges
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("head", ["head", "empty-commit"])
async def test_completed_unchanged_corpus_revalidates_only_when_the_head_changes(
    walk, monkeypatch, head
):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    assert detail["completed"]
    detail["corpus_revision"] = 7
    await repair.write(walk.repo, _cfg(), detail)
    revision = AsyncMock(return_value=7)
    hashes = AsyncMock(wraps=walk.repo.live_file_hashes)
    monkeypatch.setattr(walk.repo, "file_corpus_revision", revision, raising=False)
    monkeypatch.setattr(walk.repo, "live_file_hashes", hashes)
    hierarchy = AsyncMock(wraps=walk.repo.hierarchy_resolution_revision)
    monkeypatch.setattr(walk.repo, "hierarchy_resolution_revision", hierarchy)
    edges = list(walk.edges)

    for _ in range(3):
        await walk.step(head=head)

    assert not walk.result.errors
    assert hashes.await_count == (0 if head == "head" else 1)
    assert hierarchy.await_count == hashes.await_count
    assert walk.edges == edges
    assert repair.read(walk.repo.state)["completed"]
    assert repair.read(walk.repo.state)["input_head"] == head


@pytest.mark.asyncio
async def test_completed_metadata_change_refreshes_revision_without_repair(walk, monkeypatch):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    detail.update(corpus_revision=6, corpus_checked_at=100)
    await repair.write(walk.repo, _cfg(), detail)
    hashes = AsyncMock(wraps=walk.repo.live_file_hashes)
    monkeypatch.setattr(walk.repo, "file_corpus_revision", AsyncMock(return_value=7))
    monkeypatch.setattr(walk.repo, "live_file_hashes", hashes)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 101), raising=False)
    edges = list(walk.edges)

    await walk.step()

    assert not walk.result.errors
    assert hashes.await_count == 1
    assert walk.edges == edges
    refreshed = repair.read(walk.repo.state)
    assert refreshed["completed"] and refreshed["through"] == detail["through"]
    assert refreshed["corpus_revision"] == 7
    assert refreshed["corpus_checked_at"] == 101
    await walk.step()
    assert hashes.await_count == 1


@pytest.mark.asyncio
async def test_periodic_validation_finds_a_symbol_only_publication(walk, monkeypatch):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    detail.update(corpus_checked_at=100, symbol_checked_at=100)
    await repair.write(walk.repo, _cfg(), detail)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 110))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", AsyncMock(return_value="changed"))
    edges = list(walk.edges)
    await walk.step()
    assert walk.edges == [*edges, ["a.cpp"]]
    assert not repair.read(walk.repo.state)["completed"]
    assert not walk.result.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [101, 111], ids=["before-interval", "periodic"])
async def test_completed_receipt_without_symbol_revision_replays_definitions(
    walk, monkeypatch, now
):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    assert detail["completed"]
    detail.pop("symbol_revision")
    detail["corpus_checked_at"] = 100
    await repair.write(walk.repo, _cfg(), detail)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    monkeypatch.setattr(walk.repo, "symbol_resolution_revision", AsyncMock(return_value="changed"))
    edges = list(walk.edges)

    await walk.step()

    assert not walk.result.errors
    assert walk.edges == [*edges, ["a.cpp"]]
    saved = repair.read(walk.repo.state)
    assert not saved["completed"] and saved["through"] == "a.cpp"
    assert saved["symbol_revision"] == "changed"


@pytest.mark.asyncio
async def test_cheap_passes_do_not_delay_validation_of_a_lost_notification(walk, monkeypatch):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    detail.update(corpus_revision=7, corpus_checked_at=100, symbol_checked_at=100)
    await repair.write(walk.repo, _cfg(), detail)
    now = SimpleNamespace(value=101)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: now.value), raising=False)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    monkeypatch.setattr(walk.repo, "file_corpus_revision", AsyncMock(return_value=7))
    hashes = AsyncMock(return_value={**{p: "h" for p in walk.repo.paths}, "0.cpp": "changed"})
    monkeypatch.setattr(walk.repo, "live_file_hashes", hashes)
    edges = list(walk.edges)

    for now.value in (101, 105, 109):
        await walk.step()
        assert hashes.await_count == 0
        assert repair.read(walk.repo.state)["corpus_checked_at"] == 100
    now.value = 110
    await walk.step()

    assert not walk.result.errors
    assert hashes.await_count > 0
    assert walk.edges == [*edges, ["0.cpp"]]
    assert not repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["corpus_revision", "corpus_checked_at"])
async def test_completed_receipt_bootstraps_missing_corpus_validation(walk, monkeypatch, missing):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    detail.pop(missing)
    await repair.write(walk.repo, _cfg(), detail)
    hashes = AsyncMock(wraps=walk.repo.live_file_hashes)
    monkeypatch.setattr(walk.repo, "live_file_hashes", hashes)
    edges = list(walk.edges)
    await walk.step()
    assert hashes.await_count == 1
    assert walk.edges == edges
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_failed_revision_read_cannot_certify_completed_repair(walk, monkeypatch):
    from unittest.mock import AsyncMock

    for _ in range(6):
        await walk.step()
    before = dict(walk.repo.state)
    monkeypatch.setattr(
        walk.repo,
        "file_corpus_revision",
        AsyncMock(side_effect=RuntimeError("counter unavailable")),
    )
    await walk.step()
    assert walk.result.errors
    assert walk.repo.state == before


@pytest.mark.asyncio
async def test_completion_keeps_revision_from_before_the_final_hash_read(walk, monkeypatch):
    from unittest.mock import AsyncMock

    for _ in range(4):
        await walk.step()
    revision = SimpleNamespace(value=7)
    original = walk.repo.live_file_hashes
    reads = 0

    async def publish_after_read(*args):
        nonlocal reads
        hashes = await original(*args)
        reads += 1
        if reads == 3:
            walk.repo.paths.append("0.cpp")
            revision.value = 8
        return hashes

    monkeypatch.setattr(
        walk.repo, "file_corpus_revision", AsyncMock(side_effect=lambda *_: revision.value)
    )
    monkeypatch.setattr(walk.repo, "live_file_hashes", publish_after_read)
    await walk.step()
    assert not repair.read(walk.repo.state)["completed"]
    assert repair.read(walk.repo.state)["phase"] == "definitions"
    await walk.step()
    assert walk.definitions[-1] == ["0.cpp"]
    assert not repair.read(walk.repo.state)["completed"]


@pytest.fixture
def partial_walk(walk, monkeypatch):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents
    from server.code.app.index.round_reads import RoundReads

    walk.repo.state = _state("new", {"completed": True}, stages=CUR)
    _edge_receipt(walk.repo)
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
@pytest.mark.parametrize("failure", ["no-reply", "exception"])
async def test_a_failed_primary_read_does_not_advance_the_dependency_frontier(
    partial_walk, monkeypatch, tmp_path, round_files, failure
):
    from server.code.app.index import gitrepo
    from tests.unit.test_code_ingest_git_text import _mirror

    walk = partial_walk
    git_dir, head = _mirror(tmp_path, {p: b"x" for p in walk.repo.paths})
    cfg = _cfg()
    cfg.git_dir = git_dir
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    failed = False

    async def read(git_dir, sha, path, **kwargs):
        nonlocal failed
        if path == "a.cpp" and not failed:
            failed = True
            if failure == "exception":
                raise gitrepo.GitError("temporary primary read failure")
            return None
        return b"x"

    monkeypatch.setattr(gitrepo, "show_file", read)
    first = CodeIngestResult()
    await ingest_pass._maybe_rechunk(walk.repo, cfg, head, first)
    assert failed and first.errors
    detail = repair.read(walk.repo.state)
    assert detail["through"] == "" and not detail.get("completed")
    assert "a.cpp" not in walk.durable

    recovered = CodeIngestResult()
    await ingest_pass._maybe_rechunk(walk.repo, cfg, head, recovered)
    assert not recovered.errors
    assert walk.durable == walk.repo.paths
    assert repair.read(walk.repo.state)["completed"]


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
async def test_branch_tip_changes_preserve_an_unchanged_dependency_prefix(
    partial_walk, monkeypatch, round_files
):
    walk = partial_walk
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    for index, path in enumerate(walk.repo.paths):
        await walk.step(
            head=f"empty-commit-{index}", budget=SimpleNamespace(stop_after=walk.now + 0.5)
        )
        assert walk.started == walk.durable == walk.repo.paths[: index + 1]
        assert repair.read(walk.repo.state)["through"] == path
        assert not walk.result.errors
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
async def test_suffix_content_edits_between_pages_preserve_progress(
    partial_walk, monkeypatch, round_files
):
    walk = partial_walk
    hashes = {p: "h" for p in walk.repo.paths}

    async def live_file_hashes(*_):
        return dict(hashes)

    monkeypatch.setattr(walk.repo, "live_file_hashes", live_file_hashes)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    for index, path in enumerate(walk.repo.paths):
        hashes[walk.repo.paths[-1]] = f"comment-{index}"
        await walk.step(
            head=f"content-commit-{index}", budget=SimpleNamespace(stop_after=walk.now + 0.5)
        )
        assert walk.started == walk.durable == walk.repo.paths[: index + 1]
        assert repair.read(walk.repo.state)["through"] == path
        assert not walk.result.errors
    assert repair.read(walk.repo.state)["completed"]
    assert walk.repo.state["extractor_stamp"]["value"] == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("reader", ["manifest", "header"])
async def test_changed_external_text_reopens_its_consumers(
    partial_walk, monkeypatch, round_files, reader
):
    from unittest.mock import AsyncMock

    from server.code.app.index import ingest, ingest_headers, ingest_resolve

    walk = partial_walk
    external = "z/config.json" if reader == "manifest" else "z/header.hpp"
    hashes = {**{p: "h" for p in walk.repo.paths}, external: "old"}
    monkeypatch.setattr(
        walk.repo, "live_file_hashes", AsyncMock(side_effect=lambda *_: dict(hashes))
    )
    monkeypatch.setattr(
        "server.code.app.index.gitrepo.blob_ids_at",
        AsyncMock(side_effect=lambda _g, shas, paths: {s: {} for s in shas}),
    )
    monkeypatch.setattr(
        walk.repo, "live_text_for_path", AsyncMock(return_value="{}"), raising=False
    )
    monkeypatch.setattr(
        walk.repo,
        "chunks_of_path",
        AsyncMock(return_value=[{"content": "class A {};", "start_line": 1, "end_line": 1}]),
        raising=False,
    )
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    original_ingest = ingest.ingest_file

    async def ingest_with_input(reads, *args, **kwargs):
        if reader == "manifest":
            await ingest_resolve._package_json_text(reads, "o", "n", external)
        else:
            await ingest_headers._header_text(reads, "o", "n", external)
        return await original_ingest(reads, *args, **kwargs)

    monkeypatch.setattr(ingest, "ingest_file", ingest_with_input)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert repair.read(walk.repo.state)["through"] == "a.cpp"
    hashes[external] = "new"
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert not walk.result.errors
    assert walk.started == ["a.cpp", "a.cpp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
async def test_new_membership_candidate_reopens_its_consumers(
    partial_walk, monkeypatch, round_files
):
    from unittest.mock import AsyncMock

    from server.code.app.index import ingest

    walk = partial_walk
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(
        walk.repo, "live_paths_present", AsyncMock(return_value=set()), raising=False
    )
    original = ingest.ingest_file

    async def ingest_with_probe(reads, *args, **kwargs):
        await reads.live_paths_present("o", "n", ["z/new.py"])
        return await original(reads, *args, **kwargs)

    monkeypatch.setattr(ingest, "ingest_file", ingest_with_probe)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    walk.repo.paths.append("z/new.py")
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert not walk.result.errors
    assert walk.started == ["a.cpp", "a.cpp"]


@pytest.mark.asyncio
async def test_unindexed_external_blob_edit_reopens_a_completed_walk(walk, monkeypatch):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents, ingest_resolve

    external = "config/base.json"
    blobs = {external: "old"}
    monkeypatch.setattr(
        "server.code.app.index.gitrepo.blob_ids_at",
        AsyncMock(side_effect=lambda _g, shas, paths: {s: dict(blobs) for s in shas}),
    )
    monkeypatch.setattr(ingest_resolve, "_live_text", AsyncMock(return_value="{}"))
    original = dependents.reextract_paths

    async def reextract_with_input(*args, **kwargs):
        await ingest_resolve._package_json_text(walk.repo, "o", "n", external)
        return await original(*args, **kwargs)

    monkeypatch.setattr(dependents, "reextract_paths", reextract_with_input)
    for _ in range(6):
        await walk.step()
    assert repair.read(walk.repo.state)["completed"]
    assert external not in await walk.repo.live_file_hashes("o", "n")
    edges = len(walk.edges)
    blobs[external] = "new"
    await walk.step(head="new-head")
    assert not walk.result.errors
    assert len(walk.edges) == edges + 1
    assert walk.edges[-1] == ["a.cpp"]
    assert not repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_completed_receipt_without_input_contract_replays_at_periodic_validation(
    walk, monkeypatch
):
    for _ in range(6):
        await walk.step()
    detail = repair.read(walk.repo.state)
    detail.pop("input_revision")
    checked = detail["corpus_checked_at"]
    await repair.write(walk.repo, _cfg(), detail)
    edges = len(walk.edges)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: checked + 1))
    await walk.step()
    assert len(walk.edges) == edges
    monkeypatch.setattr(
        repair,
        "time",
        SimpleNamespace(time=lambda: checked + settings.code_reconcile_interval_seconds + 1),
    )
    await walk.step()
    assert walk.edges[-1] == ["a.cpp"]
    assert not repair.read(walk.repo.state)["completed"]
    await walk.step()
    await walk.step()
    assert repair.read(walk.repo.state)["completed"]
    edges = len(walk.edges)
    await walk.step()
    assert len(walk.edges) == edges


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
async def test_external_text_changed_by_the_flush_cannot_advance_the_frontier(
    partial_walk, monkeypatch, round_files
):
    from unittest.mock import AsyncMock

    from server.code.app.index import ingest, ingest_resolve

    walk = partial_walk
    external = "z/base.json"
    hashes = {**{p: "h" for p in walk.repo.paths}, external: "old"}
    monkeypatch.setattr(
        walk.repo, "live_file_hashes", AsyncMock(side_effect=lambda *_: dict(hashes))
    )
    monkeypatch.setattr(ingest_resolve, "_live_text", AsyncMock(return_value="{}"))
    monkeypatch.setattr(
        "server.code.app.index.gitrepo.blob_ids_at",
        AsyncMock(side_effect=lambda _g, shas, paths: {s: {} for s in shas}),
    )
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    original = ingest.ingest_file
    insert = walk.repo.insert_rows

    async def change_at_flush(table, rows):
        await insert(table, rows)
        hashes[external] = "new"

    async def ingest_with_input(reads, *args, **kwargs):
        await ingest_resolve._package_json_text(reads, "o", "n", external)
        return await original(reads, *args, **kwargs)

    monkeypatch.setattr(walk.repo, "insert_rows", change_at_flush)
    monkeypatch.setattr(ingest, "ingest_file", ingest_with_input)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert not walk.result.errors
    assert walk.durable == ["a.cpp"]
    assert repair.read(walk.repo.state)["through"] == ""
    assert not repair.read(walk.repo.state).get("completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content", "added-path"])
async def test_changed_files_invalidate_the_dependency_prefix(partial_walk, monkeypatch, change):
    walk = partial_walk
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    hashes = {p: "h" for p in walk.repo.paths}
    if change == "content":
        hashes["a.cpp"] = "changed"
    else:
        hashes["0.cpp"] = "new"

    async def live_file_hashes(*_):
        return hashes

    monkeypatch.setattr(walk.repo, "live_file_hashes", live_file_hashes)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == ["a.cpp", min(hashes)]
    assert repair.read(walk.repo.state)["through"] == min(hashes)


@pytest.mark.asyncio
async def test_files_changed_during_a_page_cannot_advance_its_prefix(partial_walk, monkeypatch):
    walk = partial_walk
    original = walk.repo.live_file_hashes
    reads = 0

    async def live_file_hashes(*args):
        nonlocal reads
        reads += 1
        hashes = await original(*args)
        if reads > 2:
            hashes["a.cpp"] = "changed"
        return hashes

    monkeypatch.setattr(walk.repo, "live_file_hashes", live_file_hashes)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == walk.durable == ["a.cpp"]
    assert repair.read(walk.repo.state)["through"] == ""
    assert not repair.read(walk.repo.state).get("completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content", "added-path"])
async def test_suffix_changed_during_a_page_keeps_its_completed_prefix(
    partial_walk, monkeypatch, change
):
    walk = partial_walk
    original = walk.repo.live_file_hashes
    reads = 0

    async def live_file_hashes(*args):
        nonlocal reads
        reads += 1
        hashes = await original(*args)
        if reads > 2:
            if change == "content":
                hashes["c.py"] = "changed"
            else:
                hashes["z.cpp"] = "new"
        return hashes

    monkeypatch.setattr(walk.repo, "live_file_hashes", live_file_hashes)
    await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == walk.durable == ["a.cpp"]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"
    for _ in range(3 if change == "added-path" else 2):
        await walk.step(budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == ["a.cpp", "b.cpp", "c.py"] + (
        ["z.cpp"] if change == "added-path" else []
    )
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_a_pending_receipt_without_a_prefix_digest_replays_once(walk):
    for _ in range(3):
        await walk.step()
    detail = repair.read(walk.repo.state)
    detail.pop("prefix_revision", None)
    await repair.write(walk.repo, _cfg(), detail)
    await walk.step()
    assert walk.edges == [["a.cpp"], ["a.cpp"]]
    await walk.step()
    assert walk.edges[-1] == ["b.cpp"]


@pytest.mark.asyncio
async def test_a_suffix_added_on_the_last_page_delays_completion(walk, monkeypatch):
    from server.code.app.index import dependents

    for _ in range(4):
        await walk.step()
    original = dependents.reextract_paths

    async def publish_suffix(*args, **kwargs):
        result = await original(*args, **kwargs)
        if args[3] == ["c.py"]:
            walk.repo.paths.append("z.cpp")
        return result

    monkeypatch.setattr(dependents, "reextract_paths", publish_suffix)
    await walk.step()
    assert repair.read(walk.repo.state)["definition_through"] == "c.py"
    assert repair.read(walk.repo.state)["phase"] == "definitions"
    assert not repair.read(walk.repo.state).get("completed")
    assert walk.repo.state["extractor_stamp"]["value"] == "old"
    for _ in range(4):
        await walk.step()
    assert walk.definitions[-1] == ["z.cpp"]
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"], ["a.cpp"], ["b.cpp"], ["c.py"], ["z.cpp"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", ["frontier", "publication", "completion"])
async def test_late_file_changes_reopen_the_completed_dependency_walk(walk, monkeypatch, interval):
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
            walk.repo.paths.append("0.cpp")
        await original(org, ns, key, value, detail)

    monkeypatch.setattr(walk.repo, "set_state", change_after_check)
    await walk.step()
    assert changed
    for _ in range(8):
        await walk.step()
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"], ["0.cpp"], ["a.cpp"], ["b.cpp"], ["c.py"]]
    assert ["0.cpp"] in walk.definitions
    assert repair.read(walk.repo.state)["completed"]
    assert not walk.result.errors


@pytest.mark.asyncio
async def test_final_definition_page_refreshes_files_before_starting_dependencies(
    walk, monkeypatch
):
    from server.code.app.index import reconcile

    original = reconcile.heal

    async def heal(*args, **kwargs):
        result = await original(*args, **kwargs)
        if len(walk.definitions) == 3:
            walk.repo.paths.append("0.cpp")
        return result

    monkeypatch.setattr(reconcile, "heal", heal)
    for _ in range(3):
        await walk.step()
    assert not walk.edges
    assert repair.read(walk.repo.state)["phase"] == "definitions"
    for _ in range(4):
        await walk.step()
    assert ["0.cpp"] in walk.definitions
    assert walk.edges == [["0.cpp"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["limit", "not-ran", "read", "late-read", "lock", "process"])
async def test_required_header_outcomes_survive_successive_dependency_passes(
    walk, monkeypatch, failure
):
    from unittest.mock import AsyncMock

    from server.code.app.index import dependents, ingest, ingest_headers
    from server.code.app.index.round_reads import RoundReads
    from server.code.domain.extract.bounded_parse import LockGaveUp, ParseTimeout
    from server.code.domain.extract.edges_treesitter import HeaderDecls
    from tests.unit.test_code_ctor_edges_header import _HEADER, _SOURCE
    from tests.unit.test_code_ctor_edges_header import _Repo as HeaderRepo
    from tests.unit.test_code_ingest_errors import _StubRepo

    class Repo(_StubRepo, HeaderRepo):
        def __init__(self):
            _StubRepo.__init__(self)
            HeaderRepo.__init__(self, {"src/Processors/Holder.h": _HEADER})

        async def name_candidate_views(self, *_):
            return {}, {}

    repo = Repo()
    paths = ["src/Processors/Holder.cpp", "src/Processors/Other.cpp"]
    walk.repo.paths = paths
    walk.repo.state = _state("new", {"completed": True}, stages=CUR)
    _edge_receipt(walk.repo)
    for method in (
        "live_chunks_for_path",
        "live_chunk_index_for_path",
        "chunks_full_by_ids",
        "live_symbols_for_path",
        "live_edges_for_path",
        "live_call_misses_for_path",
        "live_call_guards_for_path",
        "name_candidates",
        "name_candidate_views",
        "insert_rows",
        "live_paths_present",
        "chunks_of_path",
    ):
        monkeypatch.setattr(walk.repo, method, getattr(repo, method), raising=False)
    attempts = []
    original = ingest.ingest_file

    async def ingest_file(*args, path, **kwargs):
        stats = await original(*args, path=path, **kwargs)
        attempts.append((path, stats))
        return stats

    header_attempts = []

    def limited_header(*args):
        header_attempts.append(args)
        if failure == "lock":
            raise LockGaveUp("busy")
        if failure == "process":
            raise OSError("cannot start")
        raise ParseTimeout("header limit", ran=failure == "limit")

    monkeypatch.setattr(HeaderDecls, "add_source", limited_header)
    if failure == "read":
        monkeypatch.setattr(
            ingest_headers, "_header_text", AsyncMock(side_effect=ConnectionError("read failed"))
        )
    if failure == "late-read":
        monkeypatch.setattr(
            ingest_headers,
            "_present_includes",
            AsyncMock(side_effect=ConnectionError("include read failed")),
        )
        # The first header ran to its limit; the later database read still must retry.
        monkeypatch.setattr(ingest_headers, "_add_header", lambda *_: (0.0, ParseTimeout("limit")))
    monkeypatch.setattr(dependents, "reextract_paths", reextract_paths)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr("server.code.app.index.gitrepo.show_file", AsyncMock(return_value=_SOURCE))
    monkeypatch.setattr(RoundReads, "prefetch", AsyncMock())
    for _ in range(2):
        await walk.step()
    terminal = failure == "limit"
    assert [path for path, _ in attempts] == (paths if terminal else [paths[0]] * 2)
    assert all(stats.parse_terminal == terminal for _, stats in attempts)
    assert all(stats.skipped == terminal for _, stats in attempts)
    assert all(stats.error for _, stats in attempts)
    assert bool(repair.read(walk.repo.state).get("completed")) == terminal
    assert len(walk.result.errors) == (0 if terminal else 2)
    assert not repo.inserts
    if failure == "limit":
        assert len(header_attempts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("verdict", ["absent", "over-cap"])
async def test_partial_dependency_page_advances_over_a_skipped_prefix(
    partial_walk, monkeypatch, tmp_path, round_files, verdict
):
    from server.code.app.index import gitrepo
    from tests.unit.test_code_ingest_git_text import _mirror

    walk = partial_walk
    git_dir, head = _mirror(tmp_path, {"b.cpp": b"x", "c.py": b"x"})
    cfg = _cfg()
    cfg.git_dir = git_dir
    monkeypatch.setattr("tests.unit.test_code_rechunk_dependents._cfg", lambda: cfg)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)

    async def read(_git, _head, path, **kwargs):
        if path != "a.cpp":
            return b"x"
        if verdict == "over-cap":
            raise gitrepo.BlobTooLarge(path, 100, "b" * 40, 10, b"")
        return None

    monkeypatch.setattr(gitrepo, "show_file", read)
    await walk.step(head=head, budget=SimpleNamespace(stop_after=walk.now + 0.5))
    assert walk.started == walk.durable == ["b.cpp"]
    assert repair.read(walk.repo.state)["through"] == "b.cpp"
    assert repair.read(walk.repo.state)["git_input_paths"] == ["a.cpp", "b.cpp"]
    assert not repair.read(walk.repo.state).get("completed")
    await walk.step(head=head, budget=SimpleNamespace(stop_after=walk.now + 0.5))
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
    assert repair.read(walk.repo.state)["git_input_paths"] == ["a.cpp"]
    assert repair.read(walk.repo.state)["input_blobs"] == {"a.cpp": None}
    assert not repair.read(walk.repo.state).get("completed")
    await walk.step()
    assert pages == [["a.cpp", "b.cpp", "c.py"], ["b.cpp", "c.py"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("path", ["a.cpp", "odd\nname.cpp", "odd\rname.cpp"])
@pytest.mark.parametrize("verdict", ["source", "absent", "over-cap"])
async def test_old_head_completion_replays_primary_bytes_at_new_head(
    monkeypatch, tmp_path, round_files, path, verdict
):
    from hashlib import sha256

    from tests.unit.test_code_at_commit import _git
    from tests.unit.test_code_ingest_errors import _StubRepo
    from tests.unit.test_code_ingest_git_text import _mirror

    old = b"int left() { return 1; }\nint right() { return 2; }\nint caller() { return left(); }\n"
    new = old.replace(b"return left();", b"return right();")

    class Repo(_Repo, _StubRepo):
        def __init__(self):
            _Repo.__init__(self, [path], _state("current", {"completed": True}, stages=CUR))
            _StubRepo.__init__(self)
            _edge_receipt(self, "current")

        async def live_file_hashes(self, *_):
            return {path: sha256(new).hexdigest()}

        async def name_candidate_views(self, *_):
            return {}, {}

    repo, cfg = Repo(), _cfg()
    initial = (
        {} if verdict == "absent" else {path: b" " * 256 + old if verdict == "over-cap" else old}
    )
    cfg.git_dir, old_head = _mirror(tmp_path, initial)
    work = tmp_path / "w"
    (work / path).write_bytes(new)
    _git(work, "add", "-A")
    _git(work, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "new")
    new_head = _git(work, "rev-parse", "HEAD")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 128)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    monkeypatch.setattr(es, "extractor_stamp", lambda: "current")
    monkeypatch.setattr(es, "stage_stamps", lambda: CUR)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr("server.code.app.index.denylist.load_denylist", lambda *_: _none())
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="fake")
    )
    result = CodeIngestResult()
    await ingest_pass._maybe_rechunk(repo, cfg, old_head, result)
    first = repair.read(repo.state)
    assert first["completed"]
    assert first["file_revision"] == repair.file_revision(await repo.live_file_hashes())
    clock.now = 101.0
    await ingest_pass._maybe_rechunk(repo, cfg, new_head, result)
    edges = [
        r["to_qualified_name"]
        for t, rows in repo.inserts
        if t == "code_edges"
        for r in rows
        if r["edge_kind"] == "calls" and not r.get("tombstoned_at")
    ]
    assert not result.errors
    assert edges == (["left", "right"] if verdict == "source" else ["right"])
    assert repair.read(repo.state)["completed"]
    assert repair.read(repo.state)["input_head"] == new_head


@pytest.mark.asyncio
@pytest.mark.parametrize("git_dir,head", [("", "head"), ("/mirror", "")])
async def test_input_sampling_without_a_mirror_or_head_does_not_invoke_git(
    monkeypatch, git_dir, head
):
    from unittest.mock import AsyncMock

    cfg = _cfg()
    cfg.git_dir = git_dir
    reader = AsyncMock(side_effect=AssertionError("incomplete source invoked git"))
    monkeypatch.setattr("server.code.app.index.gitrepo.blob_ids_at", reader)
    assert await repair.input_blobs(cfg, head, {"a.cpp"}) == {}
    reader.assert_not_awaited()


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
    for _ in range(4):
        await walk.step()
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert walk.definitions == [["a.cpp"], ["b.cpp"], ["c.py"]]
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
    ingest_headers._header_cache.clear()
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
    _edge_receipt(walk.repo)
    await walk.step()
    assert resolved[("DB::Holder::Holder", 13)] == (W1, 1.0)


@pytest.mark.asyncio
async def test_a_header_parse_timeout_does_not_cache_a_successful_absence(monkeypatch):
    from server.code.app.index import ingest_headers
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from tests.unit.test_code_ctor_edges_header import _HEADER, _pf
    from tests.unit.test_code_ctor_edges_header import _Repo as HeaderRepo

    ingest_headers.forget_header("o", "n", "src/Processors/Holder.h")
    original = ingest_headers._add_header
    failed = False

    def timeout_once(*args):
        nonlocal failed
        if not failed:
            failed = True
            return 1.0, ParseTimeout("limit", ran=False)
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
@pytest.mark.parametrize("invalidate", ["content", "forget", "all", "namespace"])
async def test_a_header_terminal_timeout_is_shared_until_its_input_changes(monkeypatch, invalidate):
    from unittest.mock import Mock

    from server.code.app.index import ingest_headers, rechunk_inputs
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from tests.unit.test_code_ctor_edges_header import _HEADER, _pf
    from tests.unit.test_code_ctor_edges_header import _Repo as HeaderRepo

    ingest_headers.forget_headers()
    path = "src/Processors/Holder.h"
    headers = HeaderRepo({path: _HEADER})
    add = Mock(return_value=(1.0, ParseTimeout("header limit")))
    monkeypatch.setattr(ingest_headers, "_add_header", add)
    pf = _pf()

    async def read(ns="n"):
        with rechunk_inputs.capture():
            from server.code.app.index.ingest_resolve import forget_index_reads

            forget_index_reads()
            stats = FileIngestStats(path=pf.path)
            assert await ingest_headers.header_context(headers, "o", ns, pf, pf.path, stats) is None
            assert stats.error == "edges: ParseTimeout"
            assert stats.parse_terminal

    await read()
    await read()
    assert add.call_count == 1
    ns = "n"
    if invalidate == "content":
        headers.files[path] = _HEADER.replace(b"Widget", b"ChangedWidget")
    elif invalidate == "forget":
        ingest_headers.forget_header("o", "n", path)
    elif invalidate == "all":
        ingest_headers.forget_headers()
    else:
        ns = "another"
    await read(ns)
    assert add.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", ["path", "all", "timeout", "memory"])
async def test_header_timeout_publication_respects_inflight_invalidation(monkeypatch, invalidate):
    from server.code.app.index import ingest_headers
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from server.code.domain.extract.edges_treesitter import HeaderDecls

    started, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def parse(*_):
        calls.append(True)
        started.set()
        await resume.wait()
        return 1.0, ParseTimeout("limit")

    monkeypatch.setattr(ingest_headers.asyncio, "to_thread", parse)
    hd = HeaderDecls()
    first = asyncio.create_task(ingest_headers._add_header_cached("o", "n", hd, "x.h", "text"))
    await started.wait()
    if invalidate == "path":
        ingest_headers.forget_header("o", "n", "x.h")
    elif invalidate == "all":
        ingest_headers.forget_headers()
    elif invalidate == "timeout":
        monkeypatch.setattr(settings, "code_parse_timeout_s", settings.code_parse_timeout_s + 1)
    else:
        monkeypatch.setattr(settings, "code_parse_memory_mb", settings.code_parse_memory_mb + 128)
    resume.set()
    await first
    assert len(ingest_headers._header_timeouts) == 0
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_header_timeout_eviction_retries_and_keeps_caller_declarations(monkeypatch):
    from unittest.mock import Mock

    from server.code.app.index import ingest_headers
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from server.code.domain.extract.edges_treesitter import HeaderDecls

    monkeypatch.setattr(ingest_headers._header_timeouts, "_maxsize", 1)
    parse = Mock(return_value=(1.0, ParseTimeout("limit")))
    monkeypatch.setattr(ingest_headers, "_add_header", parse)
    hd = HeaderDecls(paths=["known.h"])
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    await ingest_headers._add_header_cached("o", "n", hd, "y.h", "text")
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    assert parse.call_count == 3
    assert hd.paths == ["known.h"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["code_parse_timeout_s", "code_parse_memory_mb"])
async def test_header_terminal_timeout_retries_after_policy_change(monkeypatch, field):
    from unittest.mock import Mock

    from server.code.app.index import ingest_headers
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from server.code.domain.extract.edges_treesitter import HeaderDecls

    parse = Mock(return_value=(1.0, ParseTimeout("limit")))
    monkeypatch.setattr(ingest_headers, "_add_header", parse)
    hd = HeaderDecls()
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    assert parse.call_count == 1
    monkeypatch.setattr(settings, field, getattr(settings, field) + 1)
    await ingest_headers._add_header_cached("o", "n", hd, "x.h", "text")
    assert parse.call_count == 2


@pytest.mark.asyncio
async def test_completed_symbol_walk_without_a_receipt_gets_repaired(walk):
    walk.repo.state = _state("new", {"completed": True, "stages": ["symbol"]}, stages=CUR)
    for _ in range(5):
        await walk.step()
    assert walk.definitions == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_legacy_receipt_replays_definitions_instead_of_adopting_old_writer(walk, completed):
    walk.repo.state = _state(
        "new", {"completed": True, "stages": ["symbol"], "languages": ["cpp"]}, stages=CUR
    )
    walk.repo.state[repair.KEY] = {
        "value": "new",
        "detail": json.dumps({"target": "new", "phase": "edges", "completed": completed}),
    }
    for _ in range(6):
        await walk.step()
    assert walk.definitions == [["a.cpp"], ["b.cpp"]]
    assert walk.edges == [["a.cpp"], ["b.cpp"], ["c.py"]]
    receipt = repair.read(walk.repo.state)
    assert receipt["completed"]
    assert receipt["definition_stages"] == ["symbol"]
    assert receipt["definition_languages"] == ["cpp"]


@pytest.mark.asyncio
async def test_changed_definitions_restart_the_dependency_walk(walk):
    for _ in range(3):
        await walk.step()
    await walk.repo.set_state("o", "n", "name_table", "head", detail='{"revision": 9}')
    await walk.step()
    assert walk.edges == [["a.cpp"], ["a.cpp"]]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"


@pytest.mark.asyncio
async def test_ordinary_definition_changes_restart_without_a_name_table_marker(walk, monkeypatch):
    from unittest.mock import AsyncMock

    revision = SimpleNamespace(value="before")
    monkeypatch.setattr(
        walk.repo,
        "symbol_resolution_revision",
        AsyncMock(side_effect=lambda *_: revision.value),
        raising=False,
    )
    monkeypatch.setattr(
        walk.repo,
        "symbol_corpus_revision",
        AsyncMock(side_effect=lambda *_: 1 if revision.value == "before" else 2),
    )
    for _ in range(3):
        await walk.step()
    before = repair.name_revision(walk.repo.state)
    revision.value = "after"
    await walk.step()
    assert repair.name_revision(walk.repo.state) == before
    assert walk.edges == [["a.cpp"], ["a.cpp"]]
    assert repair.read(walk.repo.state)["through"] == "a.cpp"


@pytest.mark.asyncio
async def test_a_new_suffix_path_joins_the_remaining_dependency_walk(walk):
    for _ in range(3):
        await walk.step()
    walk.repo.paths.append("d.cpp")
    for _ in range(4):
        await walk.step()
    assert walk.definitions[-1] == ["d.cpp"]
    assert walk.edges == [["a.cpp"], ["a.cpp"], ["b.cpp"], ["c.py"], ["d.cpp"]]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps,path",
    [(1, "0.cpp"), (3, "0.cpp"), (3, "d.cpp")],
    ids=["behind-definition-frontier", "during-edges-prefix", "during-edges-suffix"],
)
async def test_file_indexed_by_old_writer_is_rebuilt_before_stamp(walk, steps, path):
    for _ in range(steps):
        await walk.step()
    walk.repo.paths.append(path)
    for _ in range(12):
        await walk.step()
        if repair.read(walk.repo.state).get("completed"):
            break
    assert not walk.result.errors
    assert repair.read(walk.repo.state).get("completed")
    assert any(path in page for page in walk.definitions)


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [1, 3, 5])
async def test_same_content_overwrite_replays_definitions_after_restart(walk, monkeypatch, steps):
    from unittest.mock import AsyncMock

    versions = dict.fromkeys(walk.repo.paths, 1)
    monkeypatch.setattr(
        walk.repo, "live_file_publications", AsyncMock(side_effect=lambda *_: dict(versions))
    )
    monkeypatch.setattr(
        walk.repo, "file_corpus_revision", AsyncMock(side_effect=lambda *_: sum(versions.values()))
    )
    for _ in range(steps):
        await walk.step()
    versions["a.cpp"] = 2
    # Only persisted JSON survives; no in-memory pass state can hide the overwrite.
    walk.repo.state = json.loads(json.dumps(walk.repo.state))
    before = len(walk.definitions)
    for _ in range(10):
        await walk.step()
        if repair.read(walk.repo.state).get("completed"):
            break
    assert not walk.result.errors
    assert walk.definitions[before] == ["a.cpp"]
    assert repair.read(walk.repo.state)["completed"]


@pytest.mark.asyncio
async def test_overwrite_during_heal_does_not_checkpoint_the_other_writer(walk, monkeypatch):
    from unittest.mock import AsyncMock

    versions = dict.fromkeys(walk.repo.paths, 1)
    monkeypatch.setattr(
        walk.repo, "live_file_publications", AsyncMock(side_effect=lambda *_: dict(versions))
    )

    async def heal(_repo, _cfg, head, paths, **_kw):
        versions[paths[0]] = 3  # another writer wins after this heal published version 2
        return SimpleNamespace(
            files=1,
            attempted=1,
            errors=0,
            identical=0,
            file_stats=[SimpleNamespace(path=paths[0], file_version=2)],
        )

    monkeypatch.setattr("server.code.app.index.reconcile.heal", heal)
    await walk.step()
    receipt = repair.read(walk.repo.state)
    assert receipt["phase"] == "definitions"
    assert receipt["definition_through"] == ""
    assert receipt["definition_versions"] == {}
    assert not walk.edges
    assert not walk.result.errors


@pytest.mark.asyncio
async def test_old_writer_during_final_edge_page_reopens_definitions(walk, monkeypatch):
    from unittest.mock import AsyncMock

    versions = dict.fromkeys(walk.repo.paths, 1)
    monkeypatch.setattr(
        walk.repo, "live_file_publications", AsyncMock(side_effect=lambda *_: dict(versions))
    )
    for _ in range(4):
        await walk.step()

    async def reextract(_repo, _org, _ns, paths, **kw):
        versions["a.cpp"] = 2
        return DependentsResult(reingested=len(paths))

    monkeypatch.setattr("server.code.app.index.dependents.reextract_paths", reextract)
    await walk.step()
    receipt = repair.read(walk.repo.state)
    assert receipt["phase"] == "definitions"
    assert not receipt["completed"]
    assert receipt["definition_through"] == ""
    assert walk.repo.state["extractor_stamp"]["value"] == "old"


@pytest.mark.asyncio
async def test_new_file_publication_cannot_hide_an_old_symbol_writer(walk, monkeypatch):
    import hashlib
    import itertools

    from server.code.app.index import ingest
    from server.code.domain.extract.treesitter import ParsedFile, Symbol
    from tests.unit.test_code_ingest_stage_scope import _Repo as IngestRepo

    source = b"int f() { return 1; }\n"
    written, overwritten = asyncio.Event(), asyncio.Event()

    class RaceRepo(IngestRepo):
        async def insert_rows(self, table, rows):
            await super().insert_rows(table, rows)
            for row in rows:
                key = ("qualified_name", "symbol_id") if table == "code_symbols" else ("path",)
                live = self.live.setdefault(table, [])
                live[:] = [r for r in live if any(r[k] != row[k] for k in key)]
                live.append(dict(row))
            if table == "code_symbols" and asyncio.current_task().get_name() == "new_writer":
                written.set()
                await overwritten.wait()

    repo = RaceRepo()
    versions = itertools.count(1)
    monkeypatch.setattr("server.code.store.index.rows.version_now", lambda: next(versions))
    monkeypatch.setattr(ingest, "chunks_and_facets", lambda *_: ([], {}, [], []))

    async def no_facets(*_args, **_kwargs):
        return False

    monkeypatch.setattr(ingest, "_facet_stage", no_facets)

    async def write(return_type):
        symbol = Symbol(
            qualified_name="f",
            name="f",
            kind="function",
            signature="int f()",
            path="a.cpp",
            start_line=1,
            end_line=1,
            return_type=return_type,
        )
        return await ingest.ingest_file(
            repo,
            "o",
            "n",
            path="a.cpp",
            source=source,
            commit_sha="c" * 40,
            embedding_model="fake",
            parsed=(
                ParsedFile(path="a.cpp", lang="cpp", source=source, symbols=[symbol]),
                "",
                True,
            ),
            stages=frozenset({"symbol"}),
            live_content_hash=hashlib.sha256(source).hexdigest(),
        )

    async def old_writer():
        await written.wait()
        try:
            await write("")
        finally:
            overwritten.set()

    stats, _ = await asyncio.gather(
        asyncio.create_task(write("int"), name="new_writer"), old_writer()
    )
    assert repo.live["code_symbols"][0]["return_type"] == ""
    assert repo.live["code_files"][0]["version"] == stats.file_version
    walk.repo.paths = ["a.cpp"]

    async def file_versions(*_args):
        return {"a.cpp": stats.file_version}

    async def symbols(*_args):
        from server.code.domain.index.definition_revision import definition_outputs

        return definition_outputs(repo.live["code_symbols"])

    monkeypatch.setattr(walk.repo, "live_file_publications", file_versions)
    monkeypatch.setattr(walk.repo, "live_definition_outputs", symbols)
    detail = {
        "target": "new",
        "phase": "edges",
        "definition_through": "a.cpp",
        "definition_languages": ["cpp"],
        "definition_versions": {"a.cpp": stats.file_version},
        "definition_outputs": stats.definition_outputs,
    }
    assert await repair.validate_definitions(walk.repo, _cfg(), detail)
    assert detail["phase"] == "definitions"
    assert detail["definition_through"] == ""


@pytest.mark.asyncio
async def test_global_symbol_collision_converges_with_bounded_page_checks(walk, monkeypatch):
    from server.code.domain.index.definition_revision import definition_outputs

    actual, checked, healed = {}, [], []

    async def heal(_repo, _cfg, head, paths, **_kw):
        healed.append(list(paths))
        stats = []
        for path in paths:
            outputs = (
                definition_outputs(
                    [
                        {
                            "qualified_name": "main",
                            "symbol_id": "shared",
                            "name": "main",
                            "kind": "function",
                            "signature": "int main()",
                            "return_type": "int",
                            "path": path,
                        }
                    ]
                )
                if path.endswith(".cpp")
                else {}
            )
            actual.update(outputs)
            stats.append(SimpleNamespace(path=path, file_version=1, definition_outputs=outputs))
        return SimpleNamespace(
            files=len(paths), attempted=len(paths), errors=0, identical=0, file_stats=stats
        )

    async def read_outputs(_org, _ns, paths, expected):
        checked.append(list(paths))
        return dict(actual)

    monkeypatch.setattr("server.code.app.index.reconcile.heal", heal)
    monkeypatch.setattr(walk.repo, "live_definition_outputs", read_outputs)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 2)
    for _ in range(4):
        await walk.step()
    assert not walk.result.errors
    assert repair.read(walk.repo.state)["completed"]
    assert healed == [["a.cpp", "b.cpp"], ["c.py"]]
    assert checked[:2] == [["a.cpp", "b.cpp"], ["c.py"]]
    assert list(repair.read(walk.repo.state)["definition_outputs"].values())[0][0] == "b.cpp"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["chunk", "edge", "guard"])
async def test_non_symbol_upgrade_does_not_certify_untouched_symbols(walk, monkeypatch, stage):
    from unittest.mock import AsyncMock

    walk.repo.state = _state("old", {"completed": True}, stages={**CUR, stage: "previous"})
    _edge_receipt(walk.repo, "old")
    read = AsyncMock(return_value={"untouched": ["a.cpp", "digest", "1"]})
    monkeypatch.setattr(walk.repo, "live_definition_outputs", read)
    versions = dict.fromkeys(walk.repo.paths, 1)
    monkeypatch.setattr(
        walk.repo, "live_file_publications", AsyncMock(side_effect=lambda *_: dict(versions))
    )
    monkeypatch.setattr(
        walk.repo, "file_corpus_revision", AsyncMock(side_effect=lambda *_: sum(versions.values()))
    )
    await walk.step()
    versions["a.cpp"] += 1
    for _ in range(8):
        await walk.step()
    assert not walk.result.errors
    assert repair.read(walk.repo.state)["completed"]
    assert walk.repo.state["extractor_stamp"]["value"] == "new"
    versions["a.cpp"] += 1
    for _ in range(8):
        await walk.step()
    assert repair.read(walk.repo.state)["completed"]
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_symbol_publication_order_controls_collision_expectations(walk, monkeypatch):
    import itertools

    from server.code.app.index.ingest_reconcile import write_symbol_diff
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.treesitter import Symbol
    from server.code.domain.index.definition_revision import definition_outputs
    from tests.unit.test_code_ingest_stage_scope import _Repo as IngestRepo

    class Repo(IngestRepo):
        async def live_symbols_for_path(self, _org, _ns, path, _tier):
            return [r for r in self.live.get("code_symbols", []) if r["path"] == path]

        async def insert_rows(self, table, rows):
            await super().insert_rows(table, rows)
            live = self.live.setdefault(table, [])
            for row in rows:
                live[:] = [r for r in live if r["symbol_id"] != row["symbol_id"]]
                live.append(dict(row))

    repo = Repo()
    versions = itertools.count(1)
    monkeypatch.setattr("server.code.store.index.rows.version_now", lambda: next(versions))
    walk.repo.paths = ["a.cpp", "b.cpp"]
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 2)
    completed = []

    async def heal(_repo, _cfg, head, paths, **_kw):
        b_written, a_done = asyncio.Event(), asyncio.Event()
        stats = []

        async def write(path):
            if path == "a.cpp":
                await b_written.wait()
            result = FileIngestStats(path, file_version=1)
            symbol = Symbol(
                qualified_name="main",
                name="main",
                kind="function",
                signature="int main()",
                path=path,
                start_line=1,
                end_line=1,
                return_type="int",
            )
            await write_symbol_diff(repo, "o", "n", path, [symbol], head, result)
            if path == "b.cpp":
                b_written.set()
                await a_done.wait()
            stats.append(result)
            if path == "a.cpp":
                a_done.set()

        await asyncio.gather(*(write(path) for path in paths))
        completed.append([s.path for s in stats])
        assert repo.live["code_symbols"][0]["path"] == "a.cpp"
        return SimpleNamespace(
            files=len(paths), attempted=len(paths), errors=0, identical=0, file_stats=stats
        )

    async def outputs(*_args):
        return definition_outputs(repo.live.get("code_symbols", []))

    monkeypatch.setattr("server.code.app.index.reconcile.heal", heal)
    monkeypatch.setattr(walk.repo, "live_definition_outputs", outputs)
    for _ in range(4):
        await walk.step()
    assert completed == [["a.cpp", "b.cpp"]]
    receipt = repair.read(walk.repo.state)
    assert receipt["completed"]
    assert list(receipt["definition_outputs"].values())[0][0] == "a.cpp"
    assert not walk.result.errors


@pytest.mark.asyncio
async def test_target_change_restarts_definitions_and_the_edge_frontier(walk, monkeypatch):
    for _ in range(3):
        await walk.step()
    monkeypatch.setattr(es, "extractor_stamp", lambda: "next")
    monkeypatch.setattr(es, "stage_stamps", lambda: {**CUR, "symbol": "s2"})
    await walk.step()
    assert walk.definitions[-1] == ["a.cpp"]
    receipt = repair.read(walk.repo.state)
    assert receipt["target"] == "next"
    assert receipt["phase"] == "definitions"
    assert receipt["through"] == ""
    assert receipt["definition_through"] == "a.cpp"
    assert receipt["definition_versions"] == {"a.cpp": 1}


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
    for _ in range(14):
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

    walk.repo.state.update(_state("new", {"first_observation": True}, stages=CUR))
    assert await path_guards._guard_stage_converged(walk.repo, "o", "n")
    assert await coverage._ctor_edge_coverage(walk.repo, "o", "n") == (False, True)
    walk.repo.state.update(_state("new", {"completed": True}, stages=CUR))
    assert not await path_guards._guard_stage_converged(walk.repo, "o", "n")
    assert await coverage._ctor_edge_coverage(walk.repo, "o", "n") == (False, False)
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
