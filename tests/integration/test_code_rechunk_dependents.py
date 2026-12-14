"""A symbol migration resolves callers against its completed name table."""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration.test_code_reconcile_dependents import (
    _LIB_HELPER,
    _commit,
    _declined,
    _edges_to,
    _helper_id,
    _index,
)
from tests.integration.test_code_reconcile_dependents import (
    env as env,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("ancestor", [False, True], ids=["deleted", "live-ancestor"])
async def test_deleted_header_with_live_index_rows_cannot_complete_a_stale_caller(
    env, monkeypatch, ancestor
):
    from server.code.app.index import ingest_pass
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.settings import settings

    repo, cfg, work, embedder = env
    header, caller, fallback = "src/A/Z.h", "src/A/Holder.cpp", "src/Z.h"
    declaration = (
        b"namespace DB { struct Widget { explicit Widget(int); }; "
        b"class Holder { public: Holder(int); private: Widget widget_; }; }"
    )
    source = (
        b'#include "Z.h"\n'
        b"namespace DB { Widget::Widget(int) {} Holder::Holder(int x) : widget_(x) {} }"
    )
    files = {header: declaration, caller: source}
    if ancestor:
        files[fallback] = declaration
    old = _commit(work, files)
    await _index(repo, cfg, embedder, old, [p for p in files if p != caller] + [caller])
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert any(e["to_qualified_name"] == "DB::Widget::Widget" for e in edges)
    hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    (work / header).unlink()
    head = _commit(work, {})
    target = es.extractor_stamp()
    await repo.set_state(
        cfg.org, cfg.namespace, "extractor_stamp", target, detail='{"completed":true}'
    )
    for stage, stamp in es.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    await repair.write(repo, cfg, {"target": target, "phase": "edges", "through": ""})
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert not result.errors
    saved = repair.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert saved["through"] == caller and not saved.get("completed", False)
    assert saved["input_blobs"][header] is None
    assert (await repo.live_file_hashes(cfg.org, cfg.namespace))[header] == hashes[header]
    assert await repo.live_chunks_for_path(cfg.org, cfg.namespace, header, embedder.model_name)
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert any(e["to_qualified_name"] == "DB::Widget::Widget" for e in edges) == ancestor
    if ancestor:
        assert saved["input_blobs"][fallback]
        assert fallback in saved["input_paths"]


async def test_captured_header_write_and_deletion_refresh_ordinary_readers(env, monkeypatch):
    from server.code.app.index import ingest, ingest_headers, ingest_pass, rechunk_inputs
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.code.domain.git_blob import blob_sha
    from server.settings import settings

    repo, cfg, work, embedder = env
    header, caller = "src/Holder.h", "src/Holder.cpp"
    old = (
        b"namespace DB { struct Old { explicit Old(int); }; "
        b"struct New { explicit New(int); }; "
        b"class Holder { public: Holder(int); private: Old widget_; }; }"
    )
    new = old.replace(b"Old widget_", b"New widget_")
    source = b"namespace DB { Holder::Holder(int x) : widget_(x) {} }"
    definitions = "src/types.cpp"
    first = _commit(
        work,
        {
            header: old,
            caller: source,
            definitions: b"namespace DB { Old::Old(int) {} New::New(int) {} }",
        },
    )
    await _index(repo, cfg, embedder, first, [definitions, header, caller])
    assert (
        "Old widget_"
        in (await ingest_headers._header_text(repo, cfg.org, cfg.namespace, header))[0]
    )
    head = _commit(work, {header: new})
    hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    target = es.extractor_stamp()
    await repo.set_state(
        cfg.org, cfg.namespace, "extractor_stamp", target, detail='{"completed":true}'
    )
    for stage, stamp in es.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    await repair.write(repo, cfg, {"target": target, "phase": "edges", "through": ""})
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert not result.errors
    saved = repair.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert saved["through"] == caller
    assert saved["input_blobs"][header] == blob_sha(new)
    assert (await repo.live_file_hashes(cfg.org, cfg.namespace))[header] == hashes[header]
    calls = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert [e["to_qualified_name"] for e in calls if e["edge_kind"] == "calls"] == ["DB::New::New"]
    with rechunk_inputs.capture():
        await _index(repo, cfg, embedder, head, [header])
        assert (
            "New widget_"
            in (await ingest_headers._header_text(repo, cfg.org, cfg.namespace, header))[0]
        )
    await _index(repo, cfg, embedder, head, [caller])
    calls = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert [e["to_qualified_name"] for e in calls if e["edge_kind"] == "calls"] == ["DB::New::New"]
    with rechunk_inputs.capture():
        stats = await ingest.tombstone_file(
            repo, cfg.org, cfg.namespace, path=header, embedding_model=embedder.model_name
        )
        assert not stats.error
        assert (await ingest_headers._header_text(repo, cfg.org, cfg.namespace, header))[0] is None
    assert (await ingest_headers._header_text(repo, cfg.org, cfg.namespace, header))[0] is None
    assert not await repo.live_chunks_for_path(cfg.org, cfg.namespace, header, embedder.model_name)


@pytest.mark.parametrize("path", ["src/a.cpp", "src/odd\nname.cpp", "src/odd\rname.cpp"])
async def test_old_pinned_repair_restores_new_primary_edges_with_unchanged_corpus(
    env, monkeypatch, path
):
    from server.code.app.index import ingest_pass
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.code.domain.git_blob import blob_sha
    from server.settings import settings

    repo, cfg, work, embedder = env
    old = b"int left() { return 1; }\nint right() { return 2; }\nint caller() { return left(); }\n"
    new = old.replace(b"return left();", b"return right();")
    old_head = _commit(work, {path: old})
    await _index(repo, cfg, embedder, old_head, [path])
    new_head = _commit(work, {path: new})
    await _index(repo, cfg, embedder, new_head, [path])
    target = es.extractor_stamp()
    await repo.set_state(
        cfg.org, cfg.namespace, "extractor_stamp", target, detail='{"completed":true}'
    )
    for stage, stamp in es.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    await repair.write(repo, cfg, {"target": target, "phase": "edges", "through": ""})
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 600)
    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, old_head):
        await ingest_pass._maybe_rechunk(repo, cfg, old_head, result)
    first = repair.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert first["completed"] and path in first["git_input_paths"]
    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    assert (await repair.input_blobs(cfg, first["input_head"], {path}))[path] == blob_sha(old)
    calls = await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
    assert [e["to_qualified_name"] for e in calls if e["edge_kind"] == "calls"] == ["left"]
    clock.now = 101.0
    with git_text_source(cfg.git_dir, new_head):
        await ingest_pass._maybe_rechunk(repo, cfg, new_head, result)
    saved = repair.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert not result.errors
    assert saved["completed"] and saved["input_head"] == new_head
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == corpus
    assert (await repo.live_file_hashes(cfg.org, cfg.namespace))[path] == sha256(new).hexdigest()
    calls = await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
    assert [e["to_qualified_name"] for e in calls if e["edge_kind"] == "calls"] == ["right"]


@pytest.mark.parametrize("round_files", [0, 2])
async def test_compiler_definition_restore_during_lookup_replays_the_page(
    env, monkeypatch, round_files
):
    from server.code.app.index import ingest_pass
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.code.store.index.rows import build_row
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller = "src/a.cpp"
    head = _commit(work, {caller: b"int caller() { return helper(); }\n"})
    symbol = build_row(
        "code_symbols",
        org=cfg.org,
        namespace=cfg.namespace,
        path="src/compiler.cpp",
        tier="scip",
        qualified_name="helper",
        symbol_id="compiler-helper",
        name="helper",
        kind="function",
    )
    await repo.insert_rows("code_symbols", [symbol])
    await _index(repo, cfg, embedder, head, [caller])
    digest = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    publications = await repo.symbol_corpus_revision(cfg.org, cfg.namespace)
    target = es.extractor_stamp()
    await repo.set_state(
        cfg.org, cfg.namespace, "extractor_stamp", target, detail='{"completed":true}'
    )
    for stage, stamp in es.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    await repair.write(repo, cfg, {"target": target, "phase": "edges", "through": ""})
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    lookup = repo.name_candidate_views
    interrupted = False

    async def candidates(org, ns, names):
        nonlocal interrupted
        if interrupted or "helper" not in names:
            return await lookup(org, ns, names)
        interrupted = True
        retired = repo.tombstone_of("code_symbols", symbol)
        await repo.insert_rows("code_symbols", [retired])
        found = await lookup(org, ns, names)
        assert "helper" not in found[0]
        await repo.insert_rows(
            "code_symbols", [repo.moved_of("code_symbols", retired, tombstoned_at=None)]
        )
        return found

    monkeypatch.setattr(repo, "name_candidate_views", candidates)

    async def pass_once():
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert not result.errors
        return repair.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))

    first = await pass_once()
    assert interrupted and not first["completed"] and first["through"] == ""
    assert await repo.symbol_resolution_revision(cfg.org, cfg.namespace) == digest
    assert await repo.symbol_corpus_revision(cfg.org, cfg.namespace) == publications + 2
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert not [row for row in edges if row["edge_kind"] == "calls"]
    assert [(row[0], row[1]) for row in await _declined(repo, cfg, caller)] == [
        ("helper", "unresolved")
    ]
    for offset in (1, 2, 12):
        clock.now = 100.0 + offset
        saved = await pass_once()
        assert saved["completed"]
        edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
        assert [row["to_symbol_id"] for row in edges if row["edge_kind"] == "calls"] == [
            "compiler-helper"
        ]
        assert await repo.live_call_misses_for_path(cfg.org, cfg.namespace, caller) == []


async def test_completed_receipt_without_symbol_digest_retires_a_removed_target(env, monkeypatch):
    from server.code.app.index import ingest_pass
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a.cpp", "src/b.cpp"
    head = _commit(
        work,
        {
            caller: b"int caller() { return left(); }\n",
            definer: b"int left() { return 1; }\n",
        },
    )
    await _index(repo, cfg, embedder, head, [definer, caller])
    target = es.extractor_stamp()
    await repo.set_state(
        cfg.org, cfg.namespace, "extractor_stamp", target, detail='{"completed":true}'
    )
    for stage, stamp in es.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    await repair.write(repo, cfg, {"target": target, "phase": "edges", "through": ""})
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 10)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 600)
    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    saved = repair.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert saved["completed"]
    calls = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert [e["to_qualified_name"] for e in calls if e["edge_kind"] == "calls"] == ["left"]
    saved.pop("symbol_revision")
    await repair.write(repo, cfg, saved)
    rows = await repo.live_symbols_for_path(cfg.org, cfg.namespace, definer, "treesitter")
    assert [r["name"] for r in rows] == ["left"]
    await repo.insert_rows("code_symbols", [repo.tombstone_of("code_symbols", r) for r in rows])
    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    clock.now = 101.0
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    assert not result.errors and repair.read(state)["completed"]
    assert repair.read(state)["symbol_revision"] == await repo.symbol_resolution_revision(
        cfg.org, cfg.namespace
    )
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == corpus
    calls = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert not [e for e in calls if e["edge_kind"] == "calls"]
    assert [(m[0], m[1]) for m in await _declined(repo, cfg, caller)] == [("left", "unresolved")]


@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("failure", ["no-reply", "exception"])
@pytest.mark.parametrize("read_path", ["primary", ".loomignore", ".gitattributes"])
async def test_definition_read_failure_keeps_old_symbols_before_the_cursor(
    env, monkeypatch, round_files, failure, read_path
):
    from server.code.app.index import gitrepo, ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    path = "src/a.cpp"
    head = _commit(
        work,
        {
            path: b"int old_name() { return 1; }\n",
            ".loomignore": b"# repository policy\n",
            ".gitattributes": b"# repository attributes\n",
        },
    )
    await _index(repo, cfg, embedder, head, [path])
    head = _commit(work, {path: b"int new_name() { return 1; }\n"})
    await repo.set_state(cfg.org, cfg.namespace, "extractor_stamp", "old")
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(
            cfg.org,
            cfg.namespace,
            f"extractor_stamp_{stage}",
            "old" if stage == "symbol" else stamp,
        )
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    original = gitrepo.show_file
    failed = False

    async def read(git_dir, sha, requested, **kwargs):
        nonlocal failed
        if requested == (path if read_path == "primary" else read_path) and not failed:
            failed = True
            if failure == "exception":
                raise gitrepo.GitError("temporary definition read failure")
            return None
        return await original(git_dir, sha, requested, **kwargs)

    monkeypatch.setattr(gitrepo, "show_file", read)
    first = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, first)
    state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    detail = rechunk_dependents.read(state)
    assert failed and first.errors
    assert detail["phase"] == "definitions" and not detail.get("completed")
    assert not json.loads(state["extractor_stamp"].get("detail") or "{}").get("through")
    assert await repo.symbols_by_name(cfg.org, cfg.namespace, "old_name")
    assert not await repo.symbols_by_name(cfg.org, cfg.namespace, "new_name")
    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert not result.errors
    state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    assert rechunk_dependents.read(state)["completed"]
    assert await repo.symbols_by_name(cfg.org, cfg.namespace, "new_name")
    assert not await repo.symbols_by_name(cfg.org, cfg.namespace, "old_name")


@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("failure", ["no-reply", "exception"])
async def test_a_primary_read_failure_retries_before_publishing_completion(
    env, monkeypatch, round_files, failure
):
    from server.code.app.index import gitrepo, ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.cpp", "src/z/lib.cpp"
    head = _commit(
        work,
        {
            caller: b"namespace DB { int run() { return helper(); } }\n",
            definer: _LIB_HELPER,
        },
    )
    await _index(repo, cfg, embedder, head, [caller, definer])
    helper = await _helper_id(repo, cfg)
    assert await _declined(repo, cfg, caller)
    assert not await _edges_to(repo, cfg, caller, helper)
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        extractor_stamp.extractor_stamp(),
        detail=json.dumps({"completed": True, "stages": ["symbol"]}),
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    original = gitrepo.show_file
    failed = False

    async def read(git_dir, sha, path, **kwargs):
        nonlocal failed
        if path == caller and not failed:
            failed = True
            if failure == "exception":
                raise gitrepo.GitError("temporary primary read failure")
            return None
        return await original(git_dir, sha, path, **kwargs)

    monkeypatch.setattr(gitrepo, "show_file", read)
    first = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, first)
    detail = rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert failed and first.errors
    assert detail["through"] == "" and not detail.get("completed")
    assert await _declined(repo, cfg, caller)
    assert not await _edges_to(repo, cfg, caller, helper)
    for _ in range(2):
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert not result.errors
    detail = rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert detail["completed"]
    assert len(await _edges_to(repo, cfg, caller, helper)) == 1
    assert not await _declined(repo, cfg, caller)


@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("transient_failure", [False, True], ids=["indexed-edit", "read-retry"])
async def test_suffix_reexport_edit_rebinds_an_already_repaired_importer(
    env, monkeypatch, round_files, transient_failure
):
    from server.code.app.index import gitrepo, ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, barrel = "src/a.ts", "src/z/index.ts"
    paths = [caller, barrel, "src/z/left.ts", "src/z/right.ts"]
    head = _commit(
        work,
        {
            caller: b'import { helper } from "./z/index";\nexport function run() { return helper(); }\n',
            barrel: b'export { helper } from "./left";\n',
            paths[2]: b"export function helper() { return 1; }\n",
            paths[3]: b"export function helper() { return 2; }\n",
        },
    )
    with git_text_source(cfg.git_dir, head):
        await _index(repo, cfg, embedder, head, paths[::-1])
    current = extractor_stamp.extractor_stamp()
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        current,
        detail=json.dumps({"completed": True, "stages": ["symbol"]}),
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)

    async def step():
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert not result.errors
        return rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))

    def targets(edges):
        return [e["to_qualified_name"] for e in edges if e["edge_kind"] == "calls"]

    first = await step()
    assert first["through"] == caller
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert targets(edges) == ["src.z.left::helper"]
    symbols = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    head = _commit(work, {barrel: b'export { helper } from "./right";\n'})
    if transient_failure:
        show = gitrepo.show_file
        injected = False

        async def fail_once(git_dir, sha, path, **kwargs):
            nonlocal injected
            if path == barrel and not injected:
                injected = True
                raise gitrepo.GitError("temporary read failure")
            return await show(git_dir, sha, path, **kwargs)

        monkeypatch.setattr(gitrepo, "show_file", fail_once)
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        failed = rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
        assert injected and result.errors
        assert failed["through"] == "" and not failed.get("completed")
    else:
        with git_text_source(cfg.git_dir, head):
            await _index(repo, cfg, embedder, head, [barrel])
    assert await repo.symbol_resolution_revision(cfg.org, cfg.namespace) == symbols
    for _ in range(len(paths) + 1):
        if (await step()).get("completed"):
            break
    else:
        pytest.fail("dependency repair did not finish after the re-export edit")
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
    assert targets(edges) == ["src.z.right::helper"]


@pytest.mark.parametrize("round_files", [0, 2])
@pytest.mark.parametrize("commits", ["unchanged", "empty", "content"])
async def test_successive_partial_dependency_pages_bind_every_caller(
    env, monkeypatch, round_files, commits
):
    from server.code.app.index import dependents, ingest, ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    callers = ["src/a/caller.cpp", "src/b/caller.cpp"]
    definer = "src/z/lib.cpp"
    head = _commit(
        work,
        {
            **{
                path: f"namespace DB {{ int run{i}() {{ return helper(); }} }}\n".encode()
                for i, path in enumerate(callers)
            },
            definer: _LIB_HELPER,
        },
    )
    await _index(repo, cfg, embedder, head, [*callers, definer])
    helper = await _helper_id(repo, cfg)
    for path in callers:
        assert await _declined(repo, cfg, path)
        assert not await _edges_to(repo, cfg, path, helper)
    current = extractor_stamp.extractor_stamp()
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        current,
        detail=json.dumps({"completed": True, "stages": ["symbol"]}),
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 3)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(settings, "code_ingest_dependents_concurrency", 1)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(dependents, "time", SimpleNamespace(monotonic=lambda: clock.now))
    original = ingest.ingest_file
    started = []

    async def paced_ingest(*args, path, **kwargs):
        stats = await original(*args, path=path, **kwargs)
        if kwargs.get("edges_only"):
            started.append(path)
            clock.now += 1
        return stats

    monkeypatch.setattr(ingest, "ingest_file", paced_ingest)
    for index, path in enumerate([*callers, definer]):
        if commits == "content":
            head = _commit(work, {definer: _LIB_HELPER + f"// comment {index}\n".encode()})
            await _index(repo, cfg, embedder, head, [definer])
        elif commits == "empty":
            process = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(work),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "--allow-empty",
                "-m",
                "empty",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
            assert process.returncode == 0, (stdout, stderr)
            head = _commit_id(work)
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(
                repo, cfg, head, result, budget=SimpleNamespace(stop_after=clock.now + 0.5)
            )
        assert result.errors == []
        assert started == [*callers, definer][: index + 1]
        state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
        assert rechunk_dependents.read(state)["through"] == path
        assert bool(rechunk_dependents.read(state).get("completed")) == (path == definer)
        for caller in callers[: index + 1]:
            assert len(await _edges_to(repo, cfg, caller, helper)) == 1
            assert await _declined(repo, cfg, caller) == []
    assert state["extractor_stamp"]["value"] == current
    assert not rechunk_dependents.pending(state)


@pytest.mark.parametrize("completed", [False, True])
async def test_ordinary_definition_edits_reopen_the_completed_prefix(env, monkeypatch, completed):
    from server.code.app.index import dependents, ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings
    from tests.integration.test_code_reconcile_dependents import _LIB

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.cpp", "src/b/lib.cpp"
    head = _commit(
        work, {caller: b"namespace DB { int run() { return helper(); } }\n", definer: _LIB_HELPER}
    )
    await _index(repo, cfg, embedder, head, [caller, definer])
    helper = await _helper_id(repo, cfg)
    current = extractor_stamp.extractor_stamp()
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        current,
        detail=json.dumps({"completed": True, "stages": ["symbol"]}),
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)
    original = dependents.reextract_paths
    visited = []

    async def reextract(*args, **kwargs):
        visited.extend(args[3])
        return await original(*args, **kwargs)

    monkeypatch.setattr(dependents, "reextract_paths", reextract)

    async def step():
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert not result.errors

    await step()
    if completed:
        await step()
    assert len(await _edges_to(repo, cfg, caller, helper)) == 1
    marker = rechunk_dependents.name_revision(await repo.all_state(cfg.org, cfg.namespace))
    head = _commit(work, {definer: _LIB})
    await _index(repo, cfg, embedder, head, [definer])
    assert rechunk_dependents.name_revision(await repo.all_state(cfg.org, cfg.namespace)) == marker
    await step()
    assert visited == [caller] + ([definer] if completed else []) + [caller]
    assert await _edges_to(repo, cfg, caller, helper) == []
    assert await _declined(repo, cfg, caller)
    await step()
    assert not rechunk_dependents.pending(await repo.all_state(cfg.org, cfg.namespace))


@pytest.mark.parametrize("completed", [False, True])
async def test_a_converged_non_symbol_heal_resumes_the_stored_dependency_receipt(
    env, monkeypatch, completed
):
    from server.code.app.index import ingest_pass, rechunk_dependents, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.cpp", "src/b/lib.cpp"
    source = b"namespace DB {\nint run0() { return helper(); }\n}\n"
    head = _commit(work, {caller: source, definer: _LIB_HELPER})
    await _index(repo, cfg, embedder, head, [caller, definer])
    helper = await _helper_id(repo, cfg)
    assert await _declined(repo, cfg, caller)
    assert not await _edges_to(repo, cfg, caller, helper)
    revision = rechunk_dependents.name_revision(await repo.all_state(cfg.org, cfg.namespace))
    await rechunk_dependents.write(
        repo,
        cfg,
        {
            "target": "old",
            "phase": "edges",
            "head": head,
            "through": caller,
            "completed": completed,
            "name_revision": revision,
        },
    )
    with git_text_source(cfg.git_dir, head):
        healed = await reconcile.heal(
            repo,
            cfg,
            head,
            [definer],
            embedder=embedder,
            stages=frozenset({"chunk"}),
            live_hashes=await repo.live_file_hashes(cfg.org, cfg.namespace),
        )
    assert healed.errors == 0
    stages = {s: f"next-{s}" for s in extractor_stamp.STAGES}
    monkeypatch.setattr(extractor_stamp, "extractor_stamp", lambda: "next")
    monkeypatch.setattr(extractor_stamp, "stage_stamps", lambda: stages)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        "next",
        detail=json.dumps({"completed": True, "stages": ["chunk"]}),
    )
    for stage, stamp in stages.items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    assert rechunk_dependents.pending(await repo.all_state(cfg.org, cfg.namespace))
    result = CodeIngestResult()
    for _ in range(3):
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert result.errors == []
    state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    assert not rechunk_dependents.pending(state)
    assert rechunk_dependents.read(state)["target"] == "next"
    assert len(await _edges_to(repo, cfg, caller, helper)) == 1
    assert await _declined(repo, cfg, caller) == []


@pytest.mark.parametrize("failure", ["terminal", "not-ran", "write"])
async def test_dependency_frontier_distinguishes_parse_verdicts_from_incomplete_writes(
    env, monkeypatch, failure
):
    from server.code.app.index import ingest_parse, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.cpp", "src/b/lib.cpp"
    source = b"namespace DB {\nint run0() { return helper(); }\n}\n"
    head = _commit(work, {caller: source, definer: _LIB_HELPER})
    await _index(repo, cfg, embedder, head, [caller, definer])
    before = await repo.live_files_for_path(cfg.org, cfg.namespace, caller)
    detail = {"target": "next", "phase": "edges", "through": ""}
    await rechunk_dependents.write(repo, cfg, detail)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    result = CodeIngestResult()
    parser, insert = ingest_parse._PARSERS["cpp"], repo.insert_rows

    def failed_parse(path, body):
        if path == caller:
            raise ParseTimeout("limit", ran=failure == "terminal")
        return parser(path, body)

    async def failed_write(table, rows):
        if table == "code_edges" and rows:
            raise RuntimeError("edge write failed")
        await insert(table, rows)

    with monkeypatch.context() as fault:
        if failure == "write":
            fault.setattr(repo, "insert_rows", failed_write)
        else:
            fault.setitem(ingest_parse._PARSERS, "cpp", failed_parse)
        if failure == "terminal":
            assert not await rechunk_dependents.repair(repo, cfg, head, detail, result, None)
        else:
            error = "edge write failed" if failure == "write" else "dependency repair failed"
            with pytest.raises(RuntimeError, match=error):
                await rechunk_dependents.repair(repo, cfg, head, detail, result, None)
    saved = rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert saved["through"] == (caller if failure == "terminal" else "")
    assert await repo.live_files_for_path(cfg.org, cfg.namespace, caller) == before
    for _ in range(2):
        await rechunk_dependents.repair(repo, cfg, head, detail, result, None)
    saved = rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
    assert saved["through"] == definer


@pytest.mark.parametrize("ran", [False, True], ids=["not-ran", "header-limit"])
@pytest.mark.parametrize("round_files", [0, 2])
async def test_required_header_limit_preserves_graph_and_classifies_page_progress(
    env, monkeypatch, ran, round_files
):
    from server.code.app.index import ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from server.code.domain.extract.edges_treesitter import HeaderDecls
    from server.settings import settings
    from tests.unit.test_code_ctor_edges_header import _HEADER, _SOURCE

    repo, cfg, work, embedder = env
    header = "src/Processors/Holder.h"
    callers = [
        "src/Processors/Holder.cpp",
        "src/Processors/Other.cpp",
        "src/Processors/Third.cpp",
    ]
    head = _commit(work, {header: _HEADER, **dict.fromkeys(callers, _SOURCE)})
    await _index(repo, cfg, embedder, head, [header, *callers])
    before = {
        path: (
            await repo.live_files_for_path(cfg.org, cfg.namespace, path),
            await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter"),
            await repo.live_call_misses_for_path(cfg.org, cfg.namespace, path),
            await repo.live_call_guards_for_path(cfg.org, cfg.namespace, path),
        )
        for path in callers
    }
    current = extractor_stamp.extractor_stamp()
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        current,
        detail=json.dumps({"completed": True, "stages": ["symbol"]}),
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    failures = []
    add_source = HeaderDecls.add_source

    def limited_header(_self, path, _source):
        failures.append(path)
        raise ParseTimeout("header limit", ran=ran)

    monkeypatch.setattr(HeaderDecls, "add_source", limited_header)
    for through in sorted([header, *callers]):
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert bool(result.errors) == (not ran)
        assert result.files_done == int(ran)
        saved = rechunk_dependents.read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
        assert saved["through"] == (through if ran else "")
    state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    saved = rechunk_dependents.read(state)
    assert bool(saved.get("completed")) == ran
    assert saved["through"] == (callers[-1] if ran else "")
    # The primary header between callers invalidates the first timeout; the two
    # subsequent callers share the next outcome across pages.
    assert len(failures) == (2 if ran else 4)
    assert rechunk_dependents.pending(state) == (not ran)
    for path in callers:
        assert (
            await repo.live_files_for_path(cfg.org, cfg.namespace, path),
            await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter"),
            await repo.live_call_misses_for_path(cfg.org, cfg.namespace, path),
            await repo.live_call_guards_for_path(cfg.org, cfg.namespace, path),
        ) == before[path]
    if not ran:
        monkeypatch.setattr(HeaderDecls, "add_source", add_source)
        for _ in range(len(callers) + 1):
            result = CodeIngestResult()
            with git_text_source(cfg.git_dir, head):
                await ingest_pass._maybe_rechunk(repo, cfg, head, result)
            assert not result.errors
        state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
        assert rechunk_dependents.read(state)["completed"]
        assert not rechunk_dependents.pending(state)


@pytest.mark.parametrize("gains_definition", [True, False], ids=["added", "removed"])
@pytest.mark.parametrize("legacy_completed", [False, True], ids=["migration", "legacy-completed"])
@pytest.mark.parametrize("transient_failure", [False, True], ids=["healthy", "retry"])
async def test_a_symbol_migration_repairs_callers_before_the_definer(
    env: Any,
    monkeypatch: pytest.MonkeyPatch,
    gains_definition: bool,
    legacy_completed: bool,
    transient_failure: bool,
) -> None:
    from server.code.app.index import ingest_parse, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.cpp", "src/b/lib.cpp"
    source = b"namespace DB {\nint run0(bool ready) { if (ready) return helper(); return 0; }\n}\n"
    head = _commit(work, {caller: source, definer: _LIB_HELPER})
    parser = ingest_parse._PARSERS["cpp"]

    def without_helper(path: str, source: bytes) -> Any:
        parsed = parser(path, source)
        if path == definer:
            parsed.symbols = [s for s in parsed.symbols if s.qualified_name != "DB::helper"]
        return parsed

    with monkeypatch.context() as old:
        if gains_definition:
            old.setitem(ingest_parse._PARSERS, "cpp", without_helper)
        await _index(repo, cfg, embedder, head, [definer, caller])
    helper = "" if gains_definition else await _helper_id(repo, cfg)
    if gains_definition:
        assert await _declined(repo, cfg, caller) == [("helper", "unresolved", 2, head)]
    else:
        assert len(await _edges_to(repo, cfg, caller, helper)) == 1

    if not gains_definition:
        monkeypatch.setitem(ingest_parse._PARSERS, "cpp", without_helper)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    stages = {s: f"new-{s}" for s in extractor_stamp.STAGES}
    monkeypatch.setattr(extractor_stamp, "extractor_stamp", lambda: "new-extractor")
    monkeypatch.setattr(extractor_stamp, "stage_stamps", lambda: stages)
    await repo.set_state(cfg.org, cfg.namespace, "extractor_stamp", "old-extractor")
    for stage in stages:
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", f"old-{stage}")

    from server.code.app.index import dependents

    original_reextract = dependents.reextract_paths
    repairs: list[list[str]] = []

    async def snapshot() -> list[Any]:
        rows = []
        for path in [caller, definer]:
            chunks = await repo.live_chunk_index_for_path(
                cfg.org, cfg.namespace, path, embedder.model_name
            )
            rows.append(
                (
                    await repo.live_files_for_path(cfg.org, cfg.namespace, path),
                    await repo.live_symbols_for_path(cfg.org, cfg.namespace, path, "treesitter"),
                    chunks,
                    await repo.chunks_full_by_ids(
                        cfg.org,
                        cfg.namespace,
                        path,
                        embedder.model_name,
                        [str(c["chunk_id"]) for c in chunks],
                    ),
                )
            )
        return [
            tuple(
                sorted(
                    sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()
                    for row in table
                )
                for table in groups
            )
            for groups in rows
        ]

    async def checked_reextract(*args, **kwargs):
        before = await snapshot()
        original_insert = repo.insert_rows
        failed = False

        async def fail_misses_once(table, rows):
            nonlocal failed
            if transient_failure and not repairs and table == "code_call_sites_unresolved" and rows:
                failed = True
                raise RuntimeError("temporary miss write failure")
            await original_insert(table, rows)

        with monkeypatch.context() as fault:
            fault.setattr(repo, "insert_rows", fail_misses_once)
            try:
                repaired = await original_reextract(*args, **kwargs)
            finally:
                assert await snapshot() == before
                repairs.append(list(args[3]))
                if failed:
                    from server.code.app.index.rechunk_dependents import read

                    pending = read(await repo.all_state_for_repair(cfg.org, cfg.namespace))
                    assert not pending.get("completed") and pending["through"] == ""
        assert await snapshot() == before, "dependency repair preserves file/symbol/vector rows"
        return repaired

    monkeypatch.setattr(dependents, "reextract_paths", checked_reextract)
    if legacy_completed:
        from server.code.app.index.reconcile import heal

        with git_text_source(cfg.git_dir, head):
            for path in [caller, definer]:
                healed = await heal(
                    repo,
                    cfg,
                    head,
                    [path],
                    embedder=embedder,
                    stages=frozenset(stages),
                    live_hashes=await repo.live_file_hashes(cfg.org, cfg.namespace),
                )
                assert healed.errors == 0
        await repo.set_state(
            cfg.org,
            cfg.namespace,
            "extractor_stamp",
            "new-extractor",
            detail=json.dumps({"completed": True, "stages": sorted(stages)}),
        )
        for stage, stamp in stages.items():
            await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)

    result = CodeIngestResult()
    for _ in range(8):
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
        detail = json.loads(state["extractor_stamp"]["detail"])
        if detail.get("completed"):
            break
    else:
        pytest.fail("migration never completed")
    assert len(result.errors) == int(transient_failure)
    assert repairs == ([[caller]] if transient_failure else []) + [[caller], [definer]]
    assert _commit_id(work) == head, "the source repository did not change"
    if gains_definition:
        helper = await _helper_id(repo, cfg)
        assert len(await _edges_to(repo, cfg, caller, helper)) == 1
        assert await _declined(repo, cfg, caller) == []
        (guard,) = await repo.live_call_guards_for_path(cfg.org, cfg.namespace, caller)
        assert guard["guards"] == ["ready"]
        assert list(guard["sites"]) == [2]
    else:
        assert await _edges_to(repo, cfg, caller, helper) == []
        assert await _declined(repo, cfg, caller) == [("helper", "unresolved", 2, head)]
        assert await repo.live_call_guards_for_path(cfg.org, cfg.namespace, caller) == []


def _commit_id(work: Any) -> str:
    from tests.integration.test_code_reconcile_dependents import _git

    return _git(work, "rev-parse", "HEAD")


@pytest.mark.parametrize("interval", ["frontier", "publication", "completion"])
async def test_a_definition_added_after_the_last_revision_check_rebinds_the_caller(
    env: Any, monkeypatch: pytest.MonkeyPatch, interval: str
) -> None:
    from server.code.app.index import ingest_pass, rechunk_dependents, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.cpp", "src/b/lib.cpp"
    head = _commit(
        work, {caller: b"namespace DB { int run() { return helper(); } }\n", definer: _LIB_HELPER}
    )
    await _index(repo, cfg, embedder, head, [caller])
    assert await _declined(repo, cfg, caller)
    current = extractor_stamp.extractor_stamp()
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        "extractor_stamp",
        current,
        detail=json.dumps({"completed": True, "stages": ["symbol"]}),
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    original = repo.set_state
    changed = False

    async def repair_definer(org, ns, key, value, detail=""):
        nonlocal changed
        data = json.loads(detail or "{}")
        trigger = (
            (
                interval == "frontier"
                and key == rechunk_dependents.KEY
                and data.get("through") == caller
            )
            or (interval == "publication" and key == "extractor_stamp" and data.get("completed"))
            or (
                interval == "completion" and key == rechunk_dependents.KEY and data.get("completed")
            )
        )
        if trigger and not changed:
            changed = True
            await _index(repo, cfg, embedder, head, [definer])
            await reconcile.record_name_table(repo, org, ns, head, by="heal", files=1, errors=0)
        await original(org, ns, key, value, detail)

    monkeypatch.setattr(repo, "set_state", repair_definer)
    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert changed
    helper = await _helper_id(repo, cfg)
    assert await _edges_to(repo, cfg, caller, helper) == []
    assert await _declined(repo, cfg, caller)
    assert rechunk_dependents.pending(await repo.all_state(cfg.org, cfg.namespace))
    for _ in range(3):
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert result.errors == []
    assert len(await _edges_to(repo, cfg, caller, helper)) == 1
    assert await _declined(repo, cfg, caller) == []
    assert not rechunk_dependents.pending(await repo.all_state(cfg.org, cfg.namespace))


@pytest.mark.parametrize("oversize", [False, True], ids=["ordinary", "oversize"])
@pytest.mark.parametrize("failure", ["guards", "misses", "buffered-misses"])
async def test_a_refused_path_remains_discoverable_until_failed_cleanup_is_replayed(
    env: Any, monkeypatch: pytest.MonkeyPatch, oversize: bool, failure: str
) -> None:
    from server.code.app.index import ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller = "src/a/caller.cpp"
    head = _commit(work, {caller: b"namespace DB { int run() { return helper(); } }\n"})
    await _index(repo, cfg, embedder, head, [caller])
    assert await _declined(repo, cfg, caller)
    _commit(work, {".loomignore": f"{caller}\n".encode()})
    head = _commit_id(work)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    if oversize:
        monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 10)
    stages = extractor_stamp.stage_stamps()
    await repo.set_state(cfg.org, cfg.namespace, "extractor_stamp", "old-extractor")
    for stage, stamp in stages.items():
        await repo.set_state(
            cfg.org,
            cfg.namespace,
            f"extractor_stamp_{stage}",
            "old-symbol" if stage == "symbol" else stamp,
        )
    result = CodeIngestResult()
    attempts = 0
    method = "live_call_guards_for_path" if failure == "guards" else "live_call_misses_for_path"
    original_read, original_insert = getattr(repo, method), repo.insert_rows

    async def read(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("temporary disclosure read failure")
        return await original_read(*args, **kwargs)

    failed_write = False

    async def insert(table, rows):
        nonlocal failed_write
        if table == "code_call_sites_unresolved" and rows and not failed_write:
            failed_write = True
            raise ConnectionError("temporary disclosure write failure")
        await original_insert(table, rows)

    with monkeypatch.context() as fault:
        if failure == "buffered-misses":
            fault.setattr(repo, "insert_rows", insert)
        else:
            fault.setattr(repo, method, read)

            async def uncached(*_args, **_kwargs):
                return {}

            fault.setattr(repo, method.replace("_for_path", "_for_paths"), uncached)
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert len(result.errors) == 1
        assert caller in await repo.live_file_hashes(cfg.org, cfg.namespace)
        assert not rechunk_dependents.read(
            await repo.all_state_for_repair(cfg.org, cfg.namespace)
        ).get("completed")
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert len(result.errors) == 1
    assert caller not in await repo.live_file_hashes(cfg.org, cfg.namespace)
    assert await repo.live_call_misses_for_path(cfg.org, cfg.namespace, caller) == []
    assert await repo.live_call_guards_for_path(cfg.org, cfg.namespace, caller) == []
    assert not rechunk_dependents.pending(await repo.all_state(cfg.org, cfg.namespace))
    if failure != "buffered-misses":
        assert attempts >= 2


@pytest.mark.parametrize("table", ["code_caller_guards", "code_call_sites_unresolved"])
async def test_cached_refusal_cleanup_flushes_before_removing_the_file_anchor(
    env: Any, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    from server.code.app.index import ingest
    from server.code.app.index.denylist import Denylist
    from server.code.app.index.round_reads import RoundReads

    repo, cfg, work, embedder = env
    first, second, definer = "src/a.cpp", "src/b.cpp", "src/lib.cpp"
    sources = {
        first: b"// empty\n",
        second: (
            b"namespace DB { int run(bool ready) { if (ready) return helper(); "
            b"return missing(); } }\n"
        ),
    }
    head = _commit(work, {**sources, definer: _LIB_HELPER})
    await _index(repo, cfg, embedder, head, [definer, first, second])
    assert await repo.live_call_guards_for_path(cfg.org, cfg.namespace, second)
    assert await repo.live_call_misses_for_path(cfg.org, cfg.namespace, second)
    # A previous cleanup retired content before disclosure cleanup failed.
    for path in sources:
        groups = {
            "code_chunks": await repo.live_chunks_for_path(
                cfg.org, cfg.namespace, path, embedder.model_name, with_embedding=True
            ),
            "code_symbols": await repo.live_symbols_for_path(
                cfg.org, cfg.namespace, path, "treesitter"
            ),
            "code_edges": await repo.live_edges_for_path(
                cfg.org, cfg.namespace, path, "treesitter"
            ),
        }
        for name, rows in groups.items():
            await repo.insert_rows(name, [repo.tombstone_of(name, r) for r in rows])
    reads = RoundReads(repo, cfg.org, cfg.namespace)
    await reads.prefetch(
        sources, Denylist(patterns=tuple(sources)), embedding_model=embedder.model_name
    )
    assert set(reads._files) == set(sources)
    original = repo.insert_rows
    failed = False

    async def insert(name, rows):
        nonlocal failed
        if name == table and rows and not failed:
            failed = True
            raise ConnectionError("temporary cached disclosure write failure")
        await original(name, rows)

    with monkeypatch.context() as fault:
        fault.setattr(repo, "insert_rows", insert)
        await ingest.tombstone_file(
            reads, cfg.org, cfg.namespace, path=first, embedding_model=embedder.model_name
        )
        try:
            await ingest.tombstone_file(
                reads, cfg.org, cfg.namespace, path=second, embedding_model=embedder.model_name
            )
            await reads.flush()
        except ConnectionError:
            pass
    assert failed
    assert await repo.live_files_for_path(cfg.org, cfg.namespace, second)
    assert reads.unwritten
    retried = await ingest.tombstone_file(
        repo, cfg.org, cfg.namespace, path=second, embedding_model=embedder.model_name
    )
    assert not retried.error
    assert await repo.live_files_for_path(cfg.org, cfg.namespace, second) == []
    assert await repo.live_call_guards_for_path(cfg.org, cfg.namespace, second) == []
    assert await repo.live_call_misses_for_path(cfg.org, cfg.namespace, second) == []


@pytest.mark.parametrize("method", ["live_call_guards_for_path", "live_call_misses_for_path"])
async def test_backfill_reports_cleanup_failure_and_retries_live_file_metadata(
    env, monkeypatch, method
):
    from types import SimpleNamespace

    from server.cli import code_backfill
    from tests.integration.test_code_reconcile_dependents import _git

    repo, cfg, work, embedder = env
    path = "src/caller.cpp"
    first = _commit(work, {path: b"namespace DB { int run() { return helper(); } }\n"})
    await _index(repo, cfg, embedder, first, [path])
    assert await _declined(repo, cfg, path)
    _git(work, "rm", "-q", path)
    _git(work, "commit", "-qm", "remove")
    head = _commit_id(work)
    run = SimpleNamespace(
        repo=repo, org=cfg.org, ns=cfg.namespace, head=head, model_name=embedder.model_name
    )
    original = getattr(repo, method)
    attempts = 0

    async def read(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("temporary backfill cleanup failure")
        return await original(*args, **kwargs)

    counters = code_backfill.index_counters()
    monkeypatch.setattr(repo, method, read)
    await code_backfill._retire_gone(run, [], counters)
    assert counters["errors"] == 1 and counters.get("retired", 0) == 0
    assert await repo.live_files_for_path(cfg.org, cfg.namespace, path)
    await code_backfill._retire_gone(run, [], counters)
    assert counters["errors"] == 1 and counters["retired"] == 1
    assert attempts == 2
    assert await repo.live_files_for_path(cfg.org, cfg.namespace, path) == []
    assert await _declined(repo, cfg, path) == []


async def test_same_symbol_keys_with_a_changed_return_type_rebind_the_receiver(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from server.code.app.index import ingest_parse, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    caller, definer = "src/a/caller.ts", "src/b/lib.ts"
    head = _commit(
        work,
        {
            caller: (
                b"import { factory } from '../b/lib';\nexport function run() {\n"
                b"  const x = factory();\n  x.dispatchWork();\n}\n"
            ),
            definer: (
                b"export class A { dispatchWork() {} }\nexport class B { dispatchWork() {} }\n"
                b"export function factory(): A { return new A(); }\n"
            ),
        },
    )
    parser = ingest_parse._PARSERS["typescript"]

    def old_return(path, source):
        parsed = parser(path, source)
        if path == definer:
            parsed.symbols = [
                replace(s, return_type="B") if s.name == "factory" else s for s in parsed.symbols
            ]
        return parsed

    with monkeypatch.context() as old:
        old.setitem(ingest_parse._PARSERS, "typescript", old_return)
        await _index(repo, cfg, embedder, head, [definer, caller])

    async def targets():
        edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
        return {
            str(e["to_qualified_name"])
            for e in edges
            if str(e["to_qualified_name"]).endswith("::dispatchWork")
        }

    before = await repo.live_symbols_for_path(cfg.org, cfg.namespace, definer, "treesitter")
    assert await targets() == {"src.b.lib::B::dispatchWork"}, {
        "symbols": [(s["name"], s.get("return_type")) for s in before],
        "edges": [
            e["to_qualified_name"]
            for e in await repo.live_edges_for_path(cfg.org, cfg.namespace, caller, "treesitter")
        ],
        "misses": [
            (m["callee_name"], m["disposition"])
            for m in await repo.live_call_misses_for_path(cfg.org, cfg.namespace, caller)
        ],
    }
    keys = {(s["name"], s["symbol_id"]) for s in before}
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(extractor_stamp, "extractor_stamp", lambda: "new-extractor")
    stages = {s: f"new-{s}" for s in extractor_stamp.STAGES}
    monkeypatch.setattr(extractor_stamp, "stage_stamps", lambda: stages)
    await repo.set_state(cfg.org, cfg.namespace, "extractor_stamp", "old-extractor")
    for stage in stages:
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", f"old-{stage}")
    result = CodeIngestResult()
    for _ in range(4):
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
    assert result.errors == []
    after = await repo.live_symbols_for_path(cfg.org, cfg.namespace, definer, "treesitter")
    assert {(s["name"], s["symbol_id"]) for s in after} == keys
    assert await targets() == {"src.b.lib::A::dispatchWork"}
    assert _commit_id(work) == head


@pytest.mark.parametrize("existing", [False, True], ids=["new-file", "changed-file"])
@pytest.mark.parametrize("failure", ["read", "timeout", "source-limit"])
async def test_header_failures_preserve_graph_and_classify_reconcile_work(
    env, monkeypatch, existing, failure
):
    from server.code.app.index import ingest_headers, reconcile
    from server.code.app.index.ingest import ingest_file
    from server.code.domain.extract.bounded_parse import ParseTimeout
    from server.code.domain.git_blob import blob_sha
    from tests.integration.test_code_reconcile_dependents import (
        _reconcile,
        _reconcile_detail,
        _text,
    )
    from tests.unit.test_code_ctor_edges_header import _HEADER, _SOURCE, W1

    repo, cfg, work, embedder = env
    path, header = "src/Processors/Holder.cpp", "src/Processors/Holder.h"
    first = _commit(work, {path: _SOURCE, header: _HEADER})
    await _index(repo, cfg, embedder, first, [header, path] if existing else [header])
    before_files = await repo.live_files_for_path(cfg.org, cfg.namespace, path)
    before_edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
    source = b"\n" + _SOURCE
    head = _commit(work, {path: source})
    ingest_headers.forget_header(cfg.org, cfg.namespace, header)

    async def failed_read(*_, **__):
        raise ConnectionError("header read failed")

    with monkeypatch.context() as fault:
        if failure == "read":
            fault.setattr(ingest_headers, "_header_text", failed_read)
        else:
            fault.setattr(
                ingest_headers,
                "_add_header",
                lambda *_: (1.0, ParseTimeout("limit", ran=failure == "source-limit")),
            )
        stats = await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=source,
            commit_sha=head,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
    assert stats.error and not stats.identical
    assert (
        await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter") == before_edges
    )
    terminal = failure == "source-limit"
    assert stats.parse_terminal == terminal
    files = await repo.live_files_for_path(cfg.org, cfg.namespace, path)
    if terminal:
        (row,) = files
        assert _text(row["indexed_commit"]) == head
        assert _text(row["blob_sha"]) == blob_sha(source)
        assert row["index_error"] == stats.error
    else:
        assert files == before_files
    selected = await reconcile.find_stale_paths(
        repo=repo,
        git_dir=cfg.git_dir,
        org=cfg.org,
        ns=cfg.namespace,
        head=head,
        in_scope=lambda p: p.startswith("src/"),
    )
    assert selected.stale == ([path] if existing and not terminal else [])
    assert list(selected.missing) == ([path] if not existing and not terminal else [])

    result = await _reconcile(repo, cfg, head)
    assert result.healed == int(existing and not terminal)
    detail = await _reconcile_detail(repo, cfg)
    assert detail["backfilled"] == int(not existing and not terminal)
    if terminal:
        assert await repo.live_files_for_path(cfg.org, cfg.namespace, path) == files
        assert (
            await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
            == before_edges
        )
        ingest_headers.forget_header(cfg.org, cfg.namespace, header)
        retried = await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=source,
            commit_sha=head,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
        assert not retried.error
    (row,) = await repo.live_files_for_path(cfg.org, cfg.namespace, path)
    assert _text(row["indexed_commit"]) == head
    assert _text(row["blob_sha"]) == blob_sha(source)
    assert row["index_error"] == ""
    edges = await _edges_to(repo, cfg, path, W1)
    assert any(
        e["from_qualified_name"] == "DB::Holder::Holder" and int(e["line"]) == 14 for e in edges
    )
