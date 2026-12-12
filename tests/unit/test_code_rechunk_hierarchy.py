"""Hierarchy changes cannot certify callers resolved before their bases."""

from __future__ import annotations

import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import rechunk_dependents as repair
from server.code.app.index import rechunk_inputs
from server.code.app.index.ingest_edges import _py_class_bases
from server.code.app.index.ingest_parse import parse_file
from server.code.app.index.ingest_reconcile import write_edge_diff
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_python import resolve_imports
from server.code.store.index import CodeRepo
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_code_extractor_stamp import _Repo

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


def _key(row):
    return tuple(row[k] for k in ("edge_kind", "from_symbol_id", "to_symbol_id", "path", "line"))


class HierarchyRepo(_Repo):
    def __init__(self):
        super().__init__(sorted(FILES))
        self.rows = {}
        self.visited = []
        self.names = {}
        for path, source in FILES.items():
            for symbol in parse_file(path, source).symbols:
                self.names.setdefault(symbol.name, []).append(
                    (symbol.id, symbol.qualified_name, symbol.kind)
                )

    async def live_edges_for_path(self, org, ns, path, tier):
        return [
            row
            for row in self.rows.values()
            if row["path"] == path and not row.get("tombstoned_at")
        ]

    async def edges_for_symbols(self, org, ns, ids, **kwargs):
        assert kwargs["edge_kinds"] == ["inherits"]
        return [
            row
            for row in self.rows.values()
            if row["from_symbol_id"] in ids
            and row["edge_kind"] == "inherits"
            and not row.get("tombstoned_at")
        ]

    async def insert_rows(self, table, rows):
        assert table == "code_edges"
        self.rows.update({_key(row): row for row in rows})

    async def hierarchy_resolution_revision(self, org, ns):
        rows = [
            (
                *_key(row),
                row["from_qualified_name"],
                row["to_qualified_name"],
                row["version"],
                str(row.get("tombstoned_at")),
            )
            for row in self.rows.values()
            if row["edge_kind"] == "inherits"
        ]
        return sha256(json.dumps(sorted(rows)).encode()).hexdigest()

    def leaf_calls(self):
        return [
            row["to_qualified_name"]
            for row in self.rows.values()
            if row["path"] == "src/a_leaf.py"
            and row["edge_kind"] == "calls"
            and not row.get("tombstoned_at")
        ]

    async def derive(self, path):
        pf = parse_file(path, FILES[path])
        pf.includes = resolve_imports(path, pf.includes, set(FILES))
        bases = await _py_class_bases(self, "o", "n", pf, self.names)
        return extract_edges_and_misses(
            pf,
            self.names,
            None,
            None,
            {"present": set(FILES), "py_present": set(FILES), "py_class_bases": bases},
        )[0]

    async def ingest(self, reads, org, ns, *, path, **kwargs):
        assert kwargs["edges_only"]
        self.visited.append(path)
        stats = FileIngestStats(path=path, edges_only=True)
        await write_edge_diff(reads, org, ns, path, await self.derive(path), "a" * 40, stats)
        return stats


@pytest.fixture
async def hierarchy(monkeypatch):
    repo = HierarchyRepo()
    cfg = SimpleNamespace(org="o", namespace="n", git_dir="")
    for path in ("src/z_base.py", "src/m_other.py", "src/a_leaf.py"):
        await write_edge_diff(
            repo, "o", "n", path, await repo.derive(path), "a" * 40, FileIngestStats(path=path)
        )
    assert repo.leaf_calls() == [TARGET]
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    monkeypatch.setattr("server.code.app.index.ingest.ingest_file", repo.ingest)
    monkeypatch.setattr(
        "server.code.app.index.gitrepo.file_at",
        AsyncMock(side_effect=lambda _git, _head, path, **kwargs: FILES[path]),
    )
    monkeypatch.setattr(
        "server.code.app.index.denylist.load_denylist", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="fake")
    )
    return repo, cfg


async def _step(repo, cfg, detail, budget=None):
    return await repair.repair(repo, cfg, "a" * 40, detail, CodeIngestResult(), budget)


@pytest.mark.asyncio
async def test_leaf_before_base_replays_after_hierarchy_repair(hierarchy):
    repo, cfg = hierarchy
    repo.rows = {
        key: row
        for key, row in repo.rows.items()
        if not (row["path"] == "src/z_base.py" and row["edge_kind"] == "inherits")
    }
    inputs = (repair.name_revision(repo.state), await repo.symbol_resolution_revision("o", "n"))
    hashes = await repo.live_file_hashes("o", "n")
    detail = {"target": "next", "phase": "edges", "through": ""}
    for _ in range(3):
        assert not await _step(repo, cfg, detail), "a changed hierarchy needs a caller replay"
    assert repo.leaf_calls() == []
    assert detail["through"] == ""
    assert inputs == (
        repair.name_revision(repo.state),
        await repo.symbol_resolution_revision("o", "n"),
    )
    assert hashes == await repo.live_file_hashes("o", "n")
    assert not await _step(repo, cfg, detail)
    assert repo.leaf_calls() == [TARGET]
    assert not await _step(repo, cfg, detail)
    assert await _step(repo, cfg, detail)
    assert repo.visited == sorted(FILES) * 2


@pytest.mark.asyncio
async def test_hierarchy_changes_do_not_starve_later_pages(hierarchy):
    repo, cfg = hierarchy
    repo.rows = {}
    detail = {"target": "next", "phase": "edges", "through": ""}
    for path in sorted(FILES):
        assert not await _step(repo, cfg, detail)
        assert repo.visited[-1] == path
    assert detail["through"] == ""
    for path in sorted(FILES):
        done = await _step(repo, cfg, detail)
        assert repo.visited[-1] == path
        assert done == (path == sorted(FILES)[-1])
    assert repo.leaf_calls() == [TARGET]


@pytest.mark.asyncio
async def test_budget_cut_keeps_dirty_sweep_progress(hierarchy, monkeypatch):
    from server.code.app.index import dependents

    repo, cfg = hierarchy
    repo.rows = {}
    detail = {"target": "next", "phase": "edges", "through": ""}
    assert not await _step(repo, cfg, detail)
    assert detail["hierarchy_dirty"]
    with monkeypatch.context() as cut:
        cut.setattr(dependents, "time", SimpleNamespace(monotonic=lambda: 10))
        assert not await _step(repo, cfg, detail, SimpleNamespace(stop_after=9))
    assert detail["through"] == "src/a_leaf.py" and detail["hierarchy_dirty"]
    assert repo.visited == ["src/a_leaf.py"]
    for _ in range(4):
        assert not await _step(repo, cfg, detail)
    assert await _step(repo, cfg, detail)
    assert repo.visited == sorted(FILES) * 2
    assert repo.leaf_calls() == [TARGET]


@pytest.mark.asyncio
async def test_completed_hierarchy_change_is_found_by_periodic_validation(hierarchy, monkeypatch):
    repo, cfg = hierarchy
    detail = {"target": "next", "phase": "edges", "through": ""}
    for _ in range(3):
        done = await _step(repo, cfg, detail)
    assert done
    detail.update(completed=True, corpus_checked_at=100)
    await repair.write(repo, cfg, detail)
    repo.rows = {
        key: row
        for key, row in repo.rows.items()
        if not (row["path"] == "src/z_base.py" and row["edge_kind"] == "inherits")
    }
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 110))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    await repair.refresh_completed(repo, cfg, repo.state, detail)
    assert not detail["completed"]
    assert detail["through"] == ""


@pytest.mark.asyncio
async def test_restored_hierarchy_replays_a_caller_resolved_during_absence(hierarchy, monkeypatch):
    repo, cfg = hierarchy
    original = repo.ingest
    interrupted = False

    async def interleaved(reads, org, ns, *, path, **kwargs):
        nonlocal interrupted
        if path != "src/a_leaf.py" or interrupted:
            return await original(reads, org, ns, path=path, **kwargs)
        interrupted = True
        base = "src/z_base.py"
        saved = await repo.derive(base)
        await write_edge_diff(
            repo,
            org,
            ns,
            base,
            [e for e in saved if e.edge_kind != "inherits"],
            "b" * 40,
            FileIngestStats(path=base, edges_only=True),
        )
        edges = await repo.derive(path)
        await write_edge_diff(
            repo, org, ns, base, saved, "a" * 40, FileIngestStats(path=base, edges_only=True)
        )
        stats = FileIngestStats(path=path, edges_only=True)
        await write_edge_diff(reads, org, ns, path, edges, "a" * 40, stats)
        return stats

    monkeypatch.setattr("server.code.app.index.ingest.ingest_file", interleaved)
    detail = {"target": "next", "phase": "edges", "through": ""}
    for _ in range(len(FILES)):
        assert not await _step(repo, cfg, detail)
    assert repo.leaf_calls() == []
    assert detail["through"] == ""
    for _ in range(len(FILES)):
        done = await _step(repo, cfg, detail)
    assert done
    assert repo.leaf_calls() == [TARGET]


@pytest.mark.asyncio
async def test_periodic_validation_detects_restored_hierarchy(hierarchy, monkeypatch):
    repo, cfg = hierarchy
    detail = {"target": "next", "phase": "edges", "through": ""}
    for _ in FILES:
        done = await _step(repo, cfg, detail)
    assert done
    detail.update(completed=True, corpus_checked_at=100)
    await repair.write(repo, cfg, detail)
    base = "src/z_base.py"
    saved = await repo.derive(base)
    await write_edge_diff(
        repo,
        "o",
        "n",
        base,
        [e for e in saved if e.edge_kind != "inherits"],
        "b" * 40,
        FileIngestStats(path=base, edges_only=True),
    )
    await write_edge_diff(
        repo, "o", "n", base, saved, "a" * 40, FileIngestStats(path=base, edges_only=True)
    )
    monkeypatch.setattr(repair, "time", SimpleNamespace(time=lambda: 110))
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 10)
    await repair.refresh_completed(repo, cfg, repo.state, detail)
    assert not detail["completed"]
    assert detail["through"] == ""


@pytest.mark.asyncio
async def test_hierarchy_revision_read_failure_preserves_frontier(hierarchy, monkeypatch):
    repo, cfg = hierarchy
    detail = {"target": "next", "phase": "edges", "through": ""}
    assert not await _step(repo, cfg, detail)
    before = dict(repo.state)
    monkeypatch.setattr(
        repo, "hierarchy_resolution_revision", AsyncMock(side_effect=RuntimeError("unavailable"))
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        await _step(repo, cfg, detail)
    assert repo.state == before


@pytest.mark.asyncio
async def test_hierarchy_revision_reads_winning_ancestry_publications():
    ch = RecordingCH().on("FROM loom.code_edges FINAL", [{"revision": "fingerprint"}])
    assert await CodeRepo(ch=ch).hierarchy_resolution_revision("o", "n") == "fingerprint"
    (statement,) = ch.calls
    assert statement.params == {"org": "o", "ns": "n"}
    assert "edge_kind = 'inherits'" in statement.sql
    assert "tombstoned_at IS NULL" not in statement.sql
    assert "tombstoned_at" in statement.sql
    assert "indexed_commit" not in statement.sql
    assert "version" in statement.sql


@pytest.mark.asyncio
@pytest.mark.parametrize("batching", [0, 2])
async def test_page_and_completed_reads_use_sequential_consistency(
    hierarchy, monkeypatch, batching
):
    from server.core.ch import query_settings, sequential_reads_active

    repo, cfg = hierarchy
    monkeypatch.setattr(settings, "code_ingest_round_files", batching)
    for method in ("all_state_for_repair", "hierarchy_resolution_revision", "edges_for_symbols"):
        original = getattr(repo, method)

        async def checked(*args, _read=original, **kwargs):
            assert sequential_reads_active()
            assert query_settings()["select_sequential_consistency"] == 1
            return await _read(*args, **kwargs)

        monkeypatch.setattr(repo, method, checked)
    detail = {"target": "next", "phase": "edges", "through": ""}
    for _ in FILES:
        done = await _step(repo, cfg, detail)
    assert done and not sequential_reads_active()
    detail.update(completed=True, corpus_checked_at=0)
    await repair.write(repo, cfg, detail)
    await repair.refresh_completed(repo, cfg, repo.state, detail)
    assert detail["completed"] and not sequential_reads_active()


@pytest.mark.asyncio
@pytest.mark.parametrize("batching", [0, 2])
async def test_keyed_ancestry_failure_preserves_calls_and_retries(hierarchy, monkeypatch, batching):
    repo, cfg = hierarchy
    monkeypatch.setattr(settings, "code_ingest_round_files", batching)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 3)
    read = repo.edges_for_symbols
    failed = True

    async def ancestry(*args, **kwargs):
        if failed:
            raise ConnectionError("ancestry unavailable")
        return await read(*args, **kwargs)

    async def ingest(reads, org, ns, *, path, **kwargs):
        stats = FileIngestStats(path=path, edges_only=True)
        try:
            edges = await repo.derive(path)
        except ConnectionError:
            stats.error = "edges: ConnectionError"
            return stats
        await write_edge_diff(reads, org, ns, path, edges, "a" * 40, stats)
        return stats

    monkeypatch.setattr(repo, "edges_for_symbols", ancestry)
    monkeypatch.setattr("server.code.app.index.ingest.ingest_file", ingest)
    revision = await repo.hierarchy_resolution_revision("o", "n")
    detail = {"target": "next", "phase": "edges", "through": ""}
    with pytest.raises(RuntimeError, match="dependency repair failed"):
        await _step(repo, cfg, detail)
    assert repo.leaf_calls() == [TARGET]
    assert detail["through"] == ""
    assert await repo.hierarchy_resolution_revision("o", "n") == revision
    failed = False
    assert await _step(repo, cfg, detail)
    assert repo.leaf_calls() == [TARGET]


@pytest.mark.asyncio
async def test_production_derivation_reports_keyed_ancestry_failure(hierarchy, monkeypatch):
    from server.code.app.index import ingest_edges

    repo, _cfg = hierarchy
    path = "src/a_leaf.py"
    pf = parse_file(path, FILES[path])
    pf.includes = resolve_imports(path, pf.includes, set(FILES))
    monkeypatch.setattr(ingest_edges, "_resolve_lane_includes", AsyncMock())
    monkeypatch.setattr(
        ingest_edges,
        "_edge_names",
        AsyncMock(return_value=SimpleNamespace(calls=repo.names, chains={}, member_sites=[])),
    )
    monkeypatch.setattr(ingest_edges, "_live_paths", AsyncMock(return_value=set(FILES)))
    monkeypatch.setattr(ingest_edges, "_py_roots_for", AsyncMock(return_value=[]))
    monkeypatch.setattr(ingest_edges, "_package_json_text", AsyncMock(return_value=""))
    monkeypatch.setattr(repo, "edges_for_symbols", AsyncMock(side_effect=ConnectionError()))
    stats = FileIngestStats(path=path, edges_only=True)
    with rechunk_inputs.capture():
        edges, _misses = await ingest_edges._derive_edges(repo, "o", "n", pf, path, stats)
    assert stats.error.startswith("edges: ConnectionError")
    assert edges == []
