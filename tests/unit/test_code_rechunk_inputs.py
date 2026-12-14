"""Repair pages share reads internally and isolate inputs from older caches."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import ingest_headers, ingest_resolve, rechunk_inputs

pytestmark = pytest.mark.asyncio


async def test_outside_flight_cannot_supply_an_unrecorded_page_read():
    started, release = asyncio.Event(), asyncio.Event()

    async def old_read():
        started.set()
        await release.wait()
        return "old"

    key = ("repair-flight", "input")
    old = asyncio.create_task(ingest_resolve.single_flight(key, old_read))
    await started.wait()
    try:
        with rechunk_inputs.capture() as inputs:

            async def fresh_read():
                rechunk_inputs.record_text("config.json")
                return "fresh"

            assert await ingest_resolve.single_flight(key, fresh_read) == "fresh"
            assert inputs.text_paths == {"config.json"}
    finally:
        release.set()
        assert await old == "old"
    assert rechunk_inputs.capture_token() == ""


async def test_warm_layout_is_recomputed_once_inside_each_page():
    repo = SimpleNamespace(
        live_path_set=AsyncMock(return_value={"pyproject.toml", "src/a.py"}),
        live_text_for_path=AsyncMock(return_value='[tool.setuptools]\npackage-dir = {"" = "src"}'),
    )
    parsed = SimpleNamespace(path="src/a.py")
    ingest_resolve.forget_index_reads()
    try:
        live = await ingest_resolve._live_paths(repo, "o", "n", parsed)
        await ingest_resolve._py_layout(repo, "o", "n", live)
        assert repo.live_text_for_path.await_count == 1
        for _ in range(2):
            with rechunk_inputs.capture() as inputs:
                live = await ingest_resolve._live_paths(repo, "o", "n", parsed)
                await asyncio.gather(
                    ingest_resolve._py_layout(repo, "o", "n", live),
                    ingest_resolve._py_layout(repo, "o", "n", live),
                )
                assert inputs.text_paths == {"pyproject.toml"}
                assert inputs.membership
            assert inputs.live_paths == {}
        assert repo.live_text_for_path.await_count == 3
        assert repo.live_path_set.await_count == 3
    finally:
        ingest_resolve.forget_index_reads()


async def test_expired_process_set_is_read_again_but_a_page_keeps_its_own_set(monkeypatch):
    monkeypatch.setattr(ingest_resolve.settings, "code_ingest_live_paths_ttl_s", 0)
    repo = SimpleNamespace(live_path_set=AsyncMock(return_value={"src/a.py"}))
    parsed = SimpleNamespace(path="src/a.py")
    ingest_resolve.forget_index_reads()
    try:
        await ingest_resolve._live_paths(repo, "o", "n", parsed)
        await ingest_resolve._live_paths(repo, "o", "n", parsed)
        assert repo.live_path_set.await_count == 2
        with rechunk_inputs.capture() as inputs:
            live = await ingest_resolve._live_paths(repo, "o", "n", parsed)
            ingest_resolve._LIVE_PATHS_CACHE.clear()
            repo.live_path_set.return_value = {"src/b.py"}
            assert await ingest_resolve._live_paths(repo, "o", "n", parsed) is live
            assert live == {"src/a.py"}
            assert inputs.membership
            assert repo.live_path_set.await_count == 3
        assert inputs.live_paths == {}
        assert await ingest_resolve._live_paths(repo, "o", "n", parsed) == {
            "src/a.py",
            "src/b.py",
        }
        assert repo.live_path_set.await_count == 4
    finally:
        ingest_resolve.forget_index_reads()


async def test_page_does_not_reuse_an_indexed_over_cap_verdict():
    repo = SimpleNamespace(live_text_for_path=AsyncMock(return_value="too long"))
    path = "repair-config.json"
    try:
        assert await ingest_resolve._live_text(repo, "o", "n", path, 4) == ""
        repo.live_text_for_path.return_value = "{}"
        with rechunk_inputs.capture() as inputs:
            assert await ingest_resolve._package_json_text(repo, "o", "n", path, 4) == "{}"
            assert inputs.text_paths == {path}
        assert repo.live_text_for_path.await_count == 2
    finally:
        ingest_resolve._EMPTY_VERDICTS.clear()
        ingest_resolve.forget_index_reads()


async def test_page_does_not_reuse_a_warm_header_text():
    repo = SimpleNamespace(
        chunks_of_path=AsyncMock(
            return_value=[{"content": "class Old {};", "start_line": 1, "end_line": 1}]
        )
    )
    path = "repair-header.hpp"
    try:
        assert (await ingest_headers._header_text(repo, "o", "n", path))[0] == "class Old {};"
        repo.chunks_of_path.return_value[0]["content"] = "class New {};"
        with rechunk_inputs.capture() as inputs:
            assert (await ingest_headers._header_text(repo, "o", "n", path))[0] == "class New {};"
            assert (await ingest_headers._header_text(repo, "o", "n", path))[1] is False
            assert inputs.text_paths == {path}
        assert repo.chunks_of_path.await_count == 2
    finally:
        ingest_headers.forget_headers()


@pytest.mark.parametrize("present", [False, True], ids=["create", "replace"])
async def test_captured_header_ingest_invalidates_ordinary_constructor_resolution(
    monkeypatch, present
):
    from server.code.app.index import ingest
    from server.code.app.index.denylist import Denylist
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
    from server.code.domain.extract.treesitter import parse_cpp
    from tests.unit.test_code_ingest_errors import _StubRepo

    class Repo(_StubRepo):
        live = present
        text = (
            "namespace DB { struct Old { explicit Old(int); }; "
            "struct New { explicit New(int); }; "
            "class Holder { public: Holder(int); private: Old widget_; }; }"
        )

        async def chunks_of_path(self, *args, **kwargs):
            return [{"content": self.text, "start_line": 1, "end_line": 1}] if self.live else []

        async def live_paths_present(self, org, ns, paths):
            return {"src/Holder.h"} & set(paths)

    ingest_headers._header_cache.clear()
    repo = Repo()
    await ingest_headers._header_text(repo, "o", "n", "src/Holder.h")
    with rechunk_inputs.capture():
        await ingest_headers._header_text(repo, "o", "n", "src/Holder.h")
        repo.text = repo.text.replace("Old widget_", "New widget_")
        repo.live = True
        stats = await ingest.ingest_file(
            repo,
            "o",
            "n",
            path="src/Holder.h",
            source=repo.text.encode(),
            commit_sha="c" * 40,
            embedding_model="fake",
            denylist=Denylist(),
        )
        assert not stats.error
        assert (
            "New widget_" in (await ingest_headers._header_text(repo, "o", "n", "src/Holder.h"))[0]
        )
    pf = parse_cpp("src/Holder.cpp", b"namespace DB { Holder::Holder(int x) : widget_(x) {} }")
    hd = await ingest_headers.header_context(
        repo, "o", "n", pf, pf.path, FileIngestStats(path=pf.path)
    )
    table = {
        "Old": [("old", "DB::Old::Old", "function")],
        "New": [("new", "DB::New::New", "function")],
    }
    edges, _ = extract_edges_and_misses(pf, table, hd)
    assert [e.to_symbol_id for e in edges if e.edge_kind == "calls"] == ["new"]


async def test_captured_header_removal_invalidates_both_read_contexts(monkeypatch):
    from server.code.app.index import ingest
    from tests.unit.test_code_ingest_errors import _StubRepo

    class Repo(_StubRepo):
        chunks = [
            {
                "org": "o",
                "namespace": "n",
                "path": "removed.hpp",
                "chunk_id": "c",
                "content": "class Old {};",
                "start_line": 1,
                "end_line": 1,
                "version": 1,
            }
        ]

        async def chunks_of_path(self, *args, **kwargs):
            return self.chunks

        async def live_chunks_for_path(self, *args, **kwargs):
            return self.chunks

        async def live_files_for_path(self, *args, **kwargs):
            return []

        async def insert_rows(self, table, rows):
            await super().insert_rows(table, rows)
            if table == "code_chunks" and rows:
                assert all(r["tombstoned_at"] is not None for r in rows)
                self.chunks = []

    ingest_headers._header_cache.clear()
    repo = Repo()
    path = "removed.hpp"
    await ingest_headers._header_text(repo, "o", "n", path)
    with rechunk_inputs.capture():
        await ingest_headers._header_text(repo, "o", "n", path)
        stats = await ingest.tombstone_file(repo, "o", "n", path=path, embedding_model="fake")
        assert not stats.error and stats.chunks_tombstoned == 1
        assert await ingest_headers._header_text(repo, "o", "n", path) == (None, True)
    assert await ingest_headers._header_text(repo, "o", "n", path) == (None, True)


async def test_captured_header_invalidation_preserves_other_scopes_and_pages(monkeypatch):
    ordinary = ("o", "n", "a.hpp")
    peers = {("peer", "n", "a.hpp"): "peer", ("o", "peer", "a.hpp"): "peer"}
    with rechunk_inputs.capture():
        other_page = ingest_headers._header_key(*ordinary)
    peers[other_page] = "other page"
    ingest_headers._header_cache.clear()
    for key, value in {ordinary: "old", **peers}.items():
        ingest_headers._header_cache.put(key, value)
    with rechunk_inputs.capture():
        current = ingest_headers._header_key(*ordinary)
        ingest_headers._header_cache.put(current, "old")
        ingest_headers.forget_header(*ordinary)
        assert len(ingest_headers._header_cache) == len(peers)
        assert all(ingest_headers._header_cache.get(key) == value for key, value in peers.items())
    ingest_headers._header_cache.put(ordinary, "ordinary")
    ingest_headers.forget_header(*ordinary)
    assert len(ingest_headers._header_cache) == len(peers)
    assert all(ingest_headers._header_cache.get(key) == value for key, value in peers.items())


async def test_capture_resets_after_cancellation():
    try:
        with rechunk_inputs.capture() as inputs:
            rechunk_inputs.record_text("config.json")
            raise asyncio.CancelledError
    except asyncio.CancelledError:
        pass
    assert rechunk_inputs.capture_token() == ""
    assert inputs.text_paths == {"config.json"}
    proxy = rechunk_inputs.MembershipRepo(SimpleNamespace())
    assert not hasattr(proxy, "live_path_set")


@pytest.mark.parametrize("failure", ["exception", "missing-reply"])
async def test_failed_git_text_read_retries_without_certifying_chunk_fallback(
    tmp_path, monkeypatch, failure
):
    from server.code.app.index import gitrepo
    from tests.unit.test_code_ingest_git_text import _mirror, _Repo

    git_dir, head = _mirror(tmp_path)
    repo = _Repo()
    original = gitrepo.show_file

    async def failed(*args, **kwargs):
        if failure == "exception":
            raise gitrepo.GitError("temporary read failure")
        return None

    try:
        with ingest_resolve.git_text_source(git_dir, head):
            monkeypatch.setattr(gitrepo, "show_file", failed)
            with rechunk_inputs.capture():
                with pytest.raises(gitrepo.GitError):
                    await ingest_resolve._package_json_text(repo, "o", "n", "packages/package.json")
            assert not repo.reads
            monkeypatch.setattr(gitrepo, "show_file", original)
            with rechunk_inputs.capture():
                text = await ingest_resolve._package_json_text(
                    repo, "o", "n", "packages/package.json"
                )
            assert text == '{"name": "@x/pkg"}' and not repo.reads
    finally:
        ingest_resolve.forget_index_reads()


@pytest.mark.parametrize("reader", ["manifest", "barrel", "config"])
async def test_verified_git_absence_in_repair_does_not_resurrect_indexed_siblings(tmp_path, reader):
    from tests.unit.test_code_ingest_git_text import _mirror

    git_dir, head = _mirror(tmp_path)
    path = "missing/index.ts" if reader == "barrel" else f"missing/{reader}.json"
    old = 'export { helper } from "./old";' if reader == "barrel" else '{"name": "old"}'
    repo = SimpleNamespace(
        live_text_for_path=AsyncMock(return_value=old),
        live_paths_present=AsyncMock(return_value={"missing/old.ts"}),
    )
    with ingest_resolve.git_text_source(git_dir, head):
        with rechunk_inputs.capture() as inputs:
            if reader == "barrel":
                assert await ingest_resolve._barrel_targets_of(repo, "o", "n", path) == ()
            elif reader == "manifest":
                assert await ingest_resolve._package_json_text(repo, "o", "n", path) == ""
            else:
                assert await ingest_resolve._live_text(repo, "o", "n", path, 1024) == ""
            assert inputs.text_paths == {path}
            repo.live_text_for_path.assert_not_awaited()
            repo.live_paths_present.assert_not_awaited()
        assert await ingest_resolve._live_text(repo, "o", "n", path, 1024) == old


@pytest.mark.parametrize("reader", ["manifest", "layout"])
async def test_verified_git_absence_reuses_verdict_without_poisoning_ordinary_reads(
    tmp_path, monkeypatch, reader
):
    from server.code.app.index import gitrepo
    from tests.unit.test_code_ingest_git_text import _mirror

    git_dir, head = _mirror(tmp_path)
    path = "missing/package.json" if reader == "manifest" else "missing/pyproject.toml"
    repo = SimpleNamespace(live_text_for_path=AsyncMock(return_value="indexed"))
    probe = AsyncMock(wraps=gitrepo.file_at)
    monkeypatch.setattr(gitrepo, "file_at", probe)
    cap = ingest_resolve.PACKAGE_JSON_MAX_BYTES
    with ingest_resolve.git_text_source(git_dir, head):
        for _ in range(2):
            with rechunk_inputs.capture() as inputs:
                if reader == "manifest":
                    assert await ingest_resolve._package_json_text(repo, "o", "n", path) == ""
                    assert await ingest_resolve._package_json_text(repo, "o", "n", path) == ""
                else:
                    layout = await ingest_resolve._py_layout(repo, "o", "n", {path})
                    assert await ingest_resolve._py_layout(repo, "o", "n", {path}) is layout
                assert ingest_resolve._is_empty_verdict("o", "n", path, cap)
                assert inputs.text_paths == {path}
                repo.live_text_for_path.assert_not_awaited()
        assert probe.await_count == 1
        assert not ingest_resolve._is_empty_verdict("o", "n", path, cap)
        assert await ingest_resolve._live_text(repo, "o", "n", path, cap) == "indexed"
