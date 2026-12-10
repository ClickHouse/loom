"""File publications invalidate completed dependency receipts without idle corpus reads."""

from __future__ import annotations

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
