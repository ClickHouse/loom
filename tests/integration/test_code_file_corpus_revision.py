"""File publications invalidate completed dependency receipts without idle corpus reads."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.code.app.index import rechunk_dependents as repair
from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row
from server.core.ch import get_client
from server.core.ch_writes import mirrored_insert_settings
from server.core.datetimes import naive_utc_now
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "receipt",
    [
        "",
        "{",
        "null",
        "[]",
        "{}",
        '{"target":"target","name_revision":"{}"}',
        '{"target":"target","name_revision":"{}","completed":1}',
        '{"target":"target","name_revision":"{}","completed":"true"}',
        '{"target":"target","name_revision":"{}","completed":null}',
        '{"target":"target","name_revision":"{}","completed":false}',
        '{"target":1,"name_revision":"{}","completed":true}',
        '{"target":"target","name_revision":1,"completed":true}',
        '{"target":"target","name_revision":"{}","completed":true,"completed":false}',
        '{"target":"target","target":"other","name_revision":"{}","completed":true}',
        '{"target":"target","name_revision":"{}","completed":true} trailing',
    ],
)
async def test_invalid_coverage_receipts_remain_pending(corpus, receipt):
    from server.code.app.path_guards import _guard_stage_converged
    from server.code.app.symbol.coverage import _ctor_state
    from server.code.domain.extract.extractor_stamp import stage_stamps

    repo, cfg = corpus
    for stage in ("edge", "guard"):
        await repo.set_state(
            cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stage_stamps()[stage]
        )
    await repo.set_state(cfg.org, cfg.namespace, "scip_ctor_calls", "1")
    await repo.set_state(cfg.org, cfg.namespace, repair.KEY, "target", detail=receipt)
    state = await repo.coverage_state(cfg.org, cfg.namespace, ["extractor_stamp_edge"])
    assert repair.KEY in state
    assert repair.pending(state)
    assert await _ctor_state(repo, cfg.org, cfg.namespace) == (True, False)
    assert not await _guard_stage_converged(repo, cfg.org, cfg.namespace)


async def test_coverage_state_preserves_sparse_rows_and_name_revision(corpus):
    from server.code.app.symbol.coverage import _ctor_state
    from server.code.domain.extract.extractor_stamp import stage_stamps

    repo, cfg = corpus
    assert await repo.coverage_state(cfg.org, cfg.namespace, []) == {}
    await repo.set_state(cfg.org, cfg.namespace, "extractor_stamp_edge", stage_stamps()["edge"])
    assert await _ctor_state(repo, cfg.org, cfg.namespace) == (False, True)
    await repo.set_state(cfg.org, cfg.namespace, "name_table", "names", detail='{"count":2}')
    names = (await repo.all_state(cfg.org, cfg.namespace))["name_table"]
    state = await repo.coverage_state(cfg.org, cfg.namespace, ["extractor_stamp_edge"] * 2)
    assert set(state) == {"extractor_stamp_edge", "name_table"}
    assert state["name_table"] == names
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        repair.KEY,
        "target",
        detail=json.dumps(
            {"target": "target", "completed": True, "name_revision": repair.name_revision(state)}
        ),
    )
    assert await _ctor_state(repo, cfg.org, cfg.namespace) == (False, True)
    await repo.set_state(cfg.org, cfg.namespace, "name_table", "names", detail='{"count":3}')
    assert await _ctor_state(repo, cfg.org, cfg.namespace) == (False, False)
    assert await repo.coverage_state(cfg.org, "other", ["extractor_stamp_edge"]) == {}
    assert await repo.coverage_state(unique_org("coverage"), cfg.namespace, []) == {}


@pytest.mark.parametrize("completed", [False, True])
async def test_api_coverage_reads_compact_dependency_receipt(corpus, completed):
    from server.code.app.path_guards import _guard_stage_converged
    from server.code.app.symbol.coverage import _ctor_state
    from server.code.domain.extract.extractor_stamp import stage_stamps

    repo, cfg = corpus
    for stage in ("edge", "guard"):
        await repo.set_state(
            cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stage_stamps()[stage]
        )
    await repo.set_state(cfg.org, cfg.namespace, "scip_ctor_calls", "1")
    await repo.set_state(cfg.org, cfg.namespace, "name_table", "names")
    state = await repo.all_state(cfg.org, cfg.namespace)
    detail = {
        "target": "target",
        "completed": completed,
        "name_revision": repair.name_revision(state),
        "input_paths": [f"src/{i:05d}/" + "a" * 40 for i in range(30000)],
    }
    await repo.set_state(cfg.org, cfg.namespace, repair.KEY, "target", detail=json.dumps(detail))
    client = repo._ch
    payloads = []

    class Measured:
        def __getattr__(self, key):
            return getattr(client, key)

        async def query_all(self, *args, **kwargs):
            rows = await client.query_all(*args, **kwargs)
            payloads.append(len(json.dumps(rows, default=str).encode()))
            return rows

    repo._ch = Measured()
    assert await _ctor_state(repo, cfg.org, cfg.namespace) == (True, completed)
    assert await _guard_stage_converged(repo, cfg.org, cfg.namespace) is completed
    assert payloads and max(payloads) < 2048


@pytest.fixture
async def corpus(ch_client):
    client = get_client()
    await client.connect()
    try:
        yield CodeRepo(), SimpleNamespace(org=unique_org("corpus"), namespace="code")
    finally:
        await client.disconnect()


@pytest.mark.parametrize("change", ["span", "kind", "signature", "return_type", "tombstone"])
async def test_symbol_resolution_revision_ignores_only_editorial_changes(corpus, change):
    repo, cfg = corpus
    row = build_row(
        "code_symbols",
        org=cfg.org,
        namespace=cfg.namespace,
        path="a.cpp",
        tier="treesitter",
        qualified_name="DB::helper",
        symbol_id="helper",
        name="helper",
        kind="function",
        signature="helper()",
        return_type="int",
        start_line=1,
        end_line=2,
    )
    empty = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    await repo.insert_rows("code_symbols", [row])
    before = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    assert before != empty
    changed = {**row, "version": row["version"] + 1}
    if change == "span":
        changed.update(start_line=5, end_line=6, doc_comment="A comment", indexed_commit="new")
    elif change == "tombstone":
        changed["tombstoned_at"] = naive_utc_now()
    else:
        changed[change] = "changed"
    await repo.insert_rows("code_symbols", [changed])
    after = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    assert (after == before) is (change == "span")
    if change == "tombstone":
        assert after == empty
    assert await repo.symbol_resolution_revision(cfg.org, "other") == empty
    assert await repo.symbol_resolution_revision(unique_org("symbols"), cfg.namespace) == empty


async def test_symbol_revision_counts_both_tiers_independent_of_publication_order(corpus):
    repo, cfg = corpus
    rows = [
        build_row(
            "code_symbols",
            org=cfg.org,
            namespace=cfg.namespace,
            path=f"{i}.cpp",
            tier=tier,
            qualified_name=f"helper{i}",
            symbol_id=f"helper{i}",
            name=f"helper{i}",
            kind="function",
        )
        for i, tier in enumerate(("treesitter", "scip"))
    ]
    await repo.insert_rows("code_symbols", rows)
    before = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    other = "reverse"
    await repo.insert_rows("code_symbols", [{**r, "namespace": other} for r in reversed(rows)])
    assert await repo.symbol_resolution_revision(cfg.org, other) == before
    await repo.insert_rows("code_symbols", [{**r, "version": r["version"] + 1} for r in rows])
    assert await repo.symbol_resolution_revision(cfg.org, cfg.namespace) == before
    await repo.insert_rows(
        "code_symbols",
        [{**rows[1], "version": rows[1]["version"] + 2, "tombstoned_at": naive_utc_now()}],
    )
    assert await repo.symbol_resolution_revision(cfg.org, cfg.namespace) != before
    assert await repo.symbol_resolution_revision(cfg.org, other) == before


async def _settle(repo, cfg):
    revision = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    state = await repo.all_state(cfg.org, cfg.namespace)
    detail = {
        "target": "extractor",
        "completed": True,
        "through": "a.cpp",
        "name_revision": repair.name_revision(state),
        "file_revision": repair.file_revision(await repo.live_file_hashes(cfg.org, cfg.namespace)),
        "corpus_revision": revision,
        "hierarchy_revision": await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace),
        "symbol_revision": await repo.symbol_resolution_revision(cfg.org, cfg.namespace),
        "symbol_corpus_revision": await repo.symbol_corpus_revision(cfg.org, cfg.namespace),
        "symbol_checked_at": repair.time.time(),
        "corpus_checked_at": repair.time.time(),
    }
    await repair.write(repo, cfg, detail)
    return detail


async def _prepare(repo, cfg):
    return await repair.prepare(
        repo,
        cfg,
        await repo.all_state(cfg.org, cfg.namespace),
        current="extractor",
        action="converged",
        stages=frozenset(),
        legacy={},
    )


@pytest.mark.destructive
async def test_corpus_revision_survives_merges_and_deduplicates_replays(corpus):
    repo, cfg = corpus
    row = build_row(
        "code_files", org=cfg.org, namespace=cfg.namespace, path="a.cpp", content_hash="a" * 64
    )
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == 0
    await repo.insert_rows("code_files", [row])
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == 1
    token = {**mirrored_insert_settings(), "insert_deduplication_token": cfg.org}
    await repo._ch.insert("loom.code_files", [row], settings=token)
    await repo._ch.insert("loom.code_files", [row], settings=token)
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == 2
    await repo._ch.insert(
        "loom.code_files",
        [row],
        settings={
            **token,
            "insert_deduplication_token": cfg.org + "-distinct",
        },
    )
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == 3
    await repo._ch.execute("OPTIMIZE TABLE loom.code_file_corpus_revision FINAL")
    await repo._ch.execute("OPTIMIZE TABLE loom.code_files FINAL")
    assert await CodeRepo().file_corpus_revision(cfg.org, cfg.namespace) == 3
    assert await repo.file_corpus_revision(cfg.org, "other") == 0
    assert await repo.file_corpus_revision(unique_org("other-corpus"), cfg.namespace) == 0


@pytest.mark.parametrize("direct", [False, True], ids=["repo", "direct"])
async def test_distinct_single_row_publications_advance_identical_count_states(corpus, direct):
    repo, cfg = corpus
    for number in range(1, 5):
        row = build_row(
            "code_files",
            org=cfg.org,
            namespace=cfg.namespace,
            path=f"{number}.cpp",
            content_hash=f"{number:x}" * 64,
        )
        if direct:
            await repo._ch.insert("loom.code_files", [row])
        else:
            await repo.insert_rows("code_files", [row])
        assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == number


@pytest.mark.parametrize("change", ["metadata", "content", "tombstone"])
async def test_completed_receipt_validates_only_changed_publications(corpus, monkeypatch, change):
    repo, cfg = corpus
    row = build_row(
        "code_files", org=cfg.org, namespace=cfg.namespace, path="a.cpp", content_hash="a" * 64
    )
    await repo.insert_rows("code_files", [row])
    settled = await _settle(repo, cfg)
    hashes = AsyncMock(wraps=repo.live_file_hashes)
    monkeypatch.setattr(repo, "live_file_hashes", hashes)
    for _ in range(3):
        assert (await _prepare(repo, cfg))["completed"]
    assert hashes.await_count == 0
    row = build_row("code_files", **{**row, "version": row["version"] + 1})
    if change == "metadata":
        row["indexed_commit"] = "b" * 40
    elif change == "content":
        row["content_hash"] = "b" * 64
    else:
        row["tombstoned_at"] = naive_utc_now()
    # Direct writers also notify the view without using CodeRepo's settings.
    await repo._ch.insert("loom.code_files", [row])
    detail = await _prepare(repo, cfg)
    assert hashes.await_count == 1
    assert detail["corpus_revision"] > settled["corpus_revision"]
    assert detail["completed"] == (change == "metadata")
    assert detail["through"] == ("a.cpp" if change == "metadata" else "")


@pytest.mark.destructive
async def test_abandoned_view_failure_is_found_by_periodic_validation(
    corpus, ch_client, monkeypatch
):
    from server.settings import settings

    repo, cfg = corpus
    row = build_row(
        "code_files", org=cfg.org, namespace=cfg.namespace, path="a.cpp", content_hash="a" * 64
    )
    await repo.insert_rows("code_files", [row])
    settled = await _settle(repo, cfg)
    ch_client.command(
        "ALTER TABLE loom.code_file_corpus_revision ADD CONSTRAINT corpus_test_failure "
        "CHECK org != {org:String}",
        parameters={"org": cfg.org},
    )
    changed = {**row, "content_hash": "b" * 64, "version": row["version"] + 1}
    try:
        with pytest.raises(DatabaseError, match="VIOLATED_CONSTRAINT"):
            ch_client.insert(
                "loom.code_files", [list(changed.values())], column_names=list(changed)
            )
    finally:
        ch_client.command(
            "ALTER TABLE loom.code_file_corpus_revision DROP CONSTRAINT corpus_test_failure"
        )
    assert await repo.live_file_hashes(cfg.org, cfg.namespace) == {"a.cpp": "b" * 64}
    assert await repo.file_corpus_revision(cfg.org, cfg.namespace) == settled["corpus_revision"]
    clock = SimpleNamespace(now=settled["corpus_checked_at"])
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    for offset in (1, 5, 9):
        clock.now = settled["corpus_checked_at"] + offset
        assert (await _prepare(repo, cfg))["completed"]
    clock.now = settled["corpus_checked_at"] + 10
    assert not (await _prepare(repo, cfg))["completed"]


@pytest.mark.parametrize("tier", ["treesitter", "scip"])
@pytest.mark.parametrize("direct", [False, True], ids=["repo", "direct"])
async def test_symbol_counter_observes_direct_writes_tombstones_and_restore(corpus, tier, direct):
    repo, cfg = corpus
    row = build_row(
        "code_symbols",
        org=cfg.org,
        namespace=cfg.namespace,
        path="a.cpp",
        tier=tier,
        qualified_name="helper",
        symbol_id="helper",
        name="helper",
        kind="function",
    )
    assert await repo.symbol_corpus_revision(cfg.org, cfg.namespace) == 0
    for number, tombstoned in enumerate((None, naive_utc_now(), None), 1):
        changed = {**row, "version": row["version"] + number, "tombstoned_at": tombstoned}
        if direct:
            await repo._ch.insert("loom.code_symbols", [changed])
        else:
            await repo.insert_rows("code_symbols", [changed])
        assert await CodeRepo().symbol_corpus_revision(cfg.org, cfg.namespace) == number
    assert await repo.symbol_corpus_revision(cfg.org, "other") == 0
    assert await repo.symbol_corpus_revision(unique_org("symbols"), cfg.namespace) == 0


@pytest.mark.parametrize("change", ["span", "signature"])
async def test_symbol_only_write_invalidates_completed_receipt(corpus, monkeypatch, change):
    repo, cfg = corpus
    row = build_row(
        "code_symbols",
        org=cfg.org,
        namespace=cfg.namespace,
        path="a.cpp",
        tier="scip",
        qualified_name="helper",
        symbol_id="helper",
        name="helper",
        kind="function",
    )
    await repo.insert_rows("code_symbols", [row])
    settled = await _settle(repo, cfg)
    digest = AsyncMock(wraps=repo.symbol_resolution_revision)
    monkeypatch.setattr(repo, "symbol_resolution_revision", digest)
    changed = {**row, "version": row["version"] + 1}
    changed.update({"start_line": 10} if change == "span" else {"signature": "helper(int)"})
    await repo._ch.insert("loom.code_symbols", [changed])
    detail = await _prepare(repo, cfg)
    assert digest.await_count == 1
    assert detail["symbol_corpus_revision"] > settled["symbol_corpus_revision"]
    assert detail["completed"] is (change == "span")


@pytest.mark.destructive
async def test_symbol_view_failure_is_found_by_final_and_periodic_validation(
    corpus, ch_client, monkeypatch
):
    from server.settings import settings

    repo, cfg = corpus
    row = build_row(
        "code_symbols",
        org=cfg.org,
        namespace=cfg.namespace,
        path="a.cpp",
        tier="scip",
        qualified_name="helper",
        symbol_id="helper",
        name="helper",
        kind="function",
    )
    await repo.insert_rows("code_symbols", [row])
    settled = await _settle(repo, cfg)
    changed = {**row, "signature": "helper(int)", "version": row["version"] + 1}
    ch_client.command(
        "ALTER TABLE loom.code_symbol_corpus_revision ADD CONSTRAINT symbol_test_failure "
        "CHECK org != {org:String}",
        parameters={"org": cfg.org},
    )
    try:
        with pytest.raises(DatabaseError, match="VIOLATED_CONSTRAINT"):
            ch_client.insert(
                "loom.code_symbols", [list(changed.values())], column_names=list(changed)
            )
    finally:
        ch_client.command(
            "ALTER TABLE loom.code_symbol_corpus_revision DROP CONSTRAINT symbol_test_failure"
        )
    assert (
        await repo.symbol_corpus_revision(cfg.org, cfg.namespace)
        == settled["symbol_corpus_revision"]
    )
    clock = SimpleNamespace(now=settled["symbol_checked_at"] + 1)
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    assert (await _prepare(repo, cfg))["completed"]
    checked = await repair.validated_symbols(repo, cfg, settled, force=True)
    assert checked["symbol_revision"] != settled["symbol_revision"]
    from server.code.app.index.dependents import DependentsResult
    from server.code.app.index.pass_budget import CodeIngestResult

    cfg.git_dir = ""
    monkeypatch.setattr(
        "server.code.app.index.dependents.reextract_paths",
        AsyncMock(return_value=DependentsResult()),
    )
    monkeypatch.setattr(
        "server.code.app.index.denylist.load_denylist", AsyncMock(return_value=None)
    )
    page = {**settled, "through": "", "completed": False}
    assert not await repair.repair(repo, cfg, "", page, CodeIngestResult(), None)
    assert page["symbol_revision"] == settled["symbol_revision"]
    assert not page["completed"]
    # Frequent file checks must not postpone the independent symbol validation.
    settled["corpus_checked_at"] = clock.now + 9
    await repair.write(repo, cfg, settled)
    clock.now = settled["symbol_checked_at"] + 10
    assert not (await _prepare(repo, cfg))["completed"]


@pytest.mark.destructive
async def test_symbol_counter_receives_retry_after_failed_view_delivery(
    corpus, ch_client, monkeypatch
):
    repo, cfg = corpus
    driver = repo._ch.client._inner
    insert = driver.insert
    sent = []

    async def measured_insert(*args, **kwargs):
        sent.append(kwargs["settings"])
        return await insert(*args, **kwargs)

    monkeypatch.setattr(driver, "insert", measured_insert)
    row = build_row(
        "code_symbols",
        org=cfg.org,
        namespace=cfg.namespace,
        path="a.cpp",
        tier="scip",
        qualified_name="helper",
        symbol_id="helper",
        name="helper",
        kind="function",
    )
    ch_client.command(
        "ALTER TABLE loom.code_symbol_corpus_revision ADD CONSTRAINT symbol_retry_failure "
        "CHECK org != {org:String}",
        parameters={"org": cfg.org},
    )
    try:
        with pytest.raises(DatabaseError, match="VIOLATED_CONSTRAINT"):
            await repo.insert_rows("code_symbols", [row])
    finally:
        ch_client.command(
            "ALTER TABLE loom.code_symbol_corpus_revision DROP CONSTRAINT symbol_retry_failure"
        )
    assert await repo.symbol_corpus_revision(cfg.org, cfg.namespace) == 0
    await repo.insert_rows("code_symbols", [row])
    assert await repo.symbol_corpus_revision(cfg.org, cfg.namespace) == 1
    assert sent
    for settings in sent:
        assert settings["async_insert"] == 0
        assert settings["wait_for_async_insert"] == 1
        assert settings["insert_deduplicate"] == 1
        assert settings["deduplicate_blocks_in_dependent_materialized_views"] == 1
