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
        assert not rechunk_dependents.read(await repo.all_state(cfg.org, cfg.namespace)).get(
            "completed"
        )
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
