"""A paged caller repair waits for a stable cross-file inheritance graph."""

from __future__ import annotations

import pytest

from tests.integration.test_code_reconcile_dependents import _commit, _index
from tests.integration.test_code_reconcile_dependents import env as env

pytestmark = pytest.mark.asyncio

FILES = {
    "src/a_leaf.py": (
        b"from src.z_base import Mid\nclass Leaf(Mid):\n"
        b"    def visit(self, x):\n        return self.process(x)\n"
    ),
    "src/m_other.py": b"class Other:\n    def process(self, x):\n        return x\n",
    "src/z_base.py": (
        b"class Compiled:\n    def process(self, x):\n        return x\n"
        b"class Mid(Compiled):\n    pass\n"
    ),
}
TARGET = "src.z_base::Compiled::process"


@pytest.mark.parametrize("round_files", [0, 2])
async def test_restored_ancestry_replays_before_completion(env, monkeypatch, round_files):
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    head = _commit(work, FILES)
    with git_text_source(cfg.git_dir, head):
        await _index(
            repo, cfg, embedder, head, ["src/z_base.py", "src/m_other.py", "src/a_leaf.py"]
        )
    rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/z_base.py", "treesitter")
    (base_edge,) = [r for r in rows if r["edge_kind"] == "inherits"]
    initial = await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace)
    read = repo.edges_for_symbols
    interrupted = False

    async def ancestry(*args, **kwargs):
        nonlocal interrupted
        if interrupted:
            return await read(*args, **kwargs)
        interrupted = True
        await repo.insert_rows("code_edges", [repo.tombstone_of("code_edges", base_edge)])
        result = await read(*args, **kwargs)
        await repo.insert_rows(
            "code_edges", [repo.moved_of("code_edges", base_edge, tombstoned_at=None)]
        )
        return result

    monkeypatch.setattr(repo, "edges_for_symbols", ancestry)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    detail = {"target": "next", "phase": "edges", "through": ""}
    with git_text_source(cfg.git_dir, head):
        for _ in FILES:
            assert not await repair.repair(repo, cfg, head, detail, CodeIngestResult(), None)
        rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/a_leaf.py", "treesitter")
        assert not [r for r in rows if r["edge_kind"] == "calls"]
        assert await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace) != initial
        assert detail["through"] == ""
        for _ in FILES:
            done = await repair.repair(repo, cfg, head, detail, CodeIngestResult(), None)
    assert done
    rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/a_leaf.py", "treesitter")
    assert [r["to_qualified_name"] for r in rows if r["edge_kind"] == "calls"] == [TARGET]


@pytest.mark.parametrize("round_files", [0, 2])
async def test_keyed_ancestry_read_failure_keeps_receipt_pending(env, monkeypatch, round_files):
    from server.code.app.index import rechunk_dependents as repair
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    head = _commit(work, FILES)
    with git_text_source(cfg.git_dir, head):
        await _index(
            repo, cfg, embedder, head, ["src/z_base.py", "src/m_other.py", "src/a_leaf.py"]
        )
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 3)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    revision = await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace)
    read = repo.edges_for_symbols
    failed = True

    async def ancestry(*args, **kwargs):
        if failed:
            raise ConnectionError("ancestry unavailable")
        return await read(*args, **kwargs)

    monkeypatch.setattr(repo, "edges_for_symbols", ancestry)
    detail = {"target": "next", "phase": "edges", "through": ""}
    with git_text_source(cfg.git_dir, head):
        with pytest.raises(RuntimeError, match="dependency repair failed"):
            await repair.repair(repo, cfg, head, detail, CodeIngestResult(), None)
    assert detail["through"] == "" and not detail.get("completed")
    rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/a_leaf.py", "treesitter")
    assert [r["to_qualified_name"] for r in rows if r["edge_kind"] == "calls"] == [TARGET]
    assert await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace) == revision
    failed = False
    with git_text_source(cfg.git_dir, head):
        assert await repair.repair(repo, cfg, head, detail, CodeIngestResult(), None)
    rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/a_leaf.py", "treesitter")
    assert [r["to_qualified_name"] for r in rows if r["edge_kind"] == "calls"] == [TARGET]


@pytest.mark.parametrize("round_files", [0, 2])
async def test_leaf_before_base_replays_before_receipt_completes(env, monkeypatch, round_files):
    from server.code.app.index import ingest_pass, rechunk_dependents
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp
    from server.settings import settings

    repo, cfg, work, embedder = env
    head = _commit(work, FILES)
    with git_text_source(cfg.git_dir, head):
        await _index(
            repo, cfg, embedder, head, ["src/z_base.py", "src/m_other.py", "src/a_leaf.py"]
        )

    async def calls():
        rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/a_leaf.py", "treesitter")
        return [r["to_qualified_name"] for r in rows if r["edge_kind"] == "calls"]

    async def ancestry():
        return await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace)

    assert await calls() == [TARGET]
    initial_hierarchy = await ancestry()
    base_rows = await repo.live_edges_for_path(
        cfg.org, cfg.namespace, "src/z_base.py", "treesitter"
    )
    (base_edge,) = [r for r in base_rows if r["edge_kind"] == "inherits"]
    await repo.insert_rows("code_edges", [repo.tombstone_of("code_edges", base_edge)])
    assert await ancestry() != initial_hierarchy
    symbols = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)

    # A completed definition walk from a build without the separate caller receipt.
    current = "hierarchy-extractor"
    monkeypatch.setattr(extractor_stamp, "extractor_stamp", lambda: current)
    await repo.set_state(
        cfg.org, cfg.namespace, "extractor_stamp", current, detail='{"completed":true}'
    )
    for stage, stamp in extractor_stamp.stage_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_{stage}", stamp)
    for lang, stamp in extractor_stamp.language_stamps().items():
        await repo.set_state(cfg.org, cfg.namespace, f"extractor_stamp_lang_{lang}", stamp)
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)

    async def step():
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert not result.errors
        return rechunk_dependents.read(
            await repo.all_state_for_repair(cfg.org, cfg.namespace)
        ), result

    detail, _ = await step()
    assert detail["through"] == "src/a_leaf.py"
    assert not detail.get("completed")
    assert await calls() == []
    detail, _ = await step()
    assert detail["through"] == "src/m_other.py"
    detail, _ = await step()
    assert not detail.get("completed"), "the base repaired ancestry after its caller page"
    assert detail["through"] == ""
    assert await calls() == []
    assert await ancestry() != initial_hierarchy
    assert await repo.symbol_resolution_revision(cfg.org, cfg.namespace) == symbols
    assert await repo.live_file_hashes(cfg.org, cfg.namespace) == hashes

    detail, _ = await step()
    assert await calls() == [TARGET]
    assert not detail.get("completed")
    detail, _ = await step()
    assert not detail.get("completed")
    detail, _ = await step()
    assert detail["completed"] and detail["through"] == "src/z_base.py"

    # Idempotent ingestion keeps the existing hierarchy publications.
    from server.code.app.index.ingest import ingest_file

    settled = await ancestry()
    with git_text_source(cfg.git_dir, head):
        await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path="src/z_base.py",
            source=FILES["src/z_base.py"],
            commit_sha=head,
            embedding_model=embedder.model_name,
            edges_only=True,
        )
    assert await ancestry() == settled
    detail, result = await step()
    assert detail["completed"]
    assert result.dependents_reingested == 0
    assert await calls() == [TARGET]
