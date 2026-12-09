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
