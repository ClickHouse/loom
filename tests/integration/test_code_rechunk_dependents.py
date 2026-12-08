"""A symbol migration resolves callers against its completed name table."""

from __future__ import annotations

import json
from hashlib import sha256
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

                    pending = read(await repo.all_state(cfg.org, cfg.namespace))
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
        state = await repo.all_state(cfg.org, cfg.namespace)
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
