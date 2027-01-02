"""A preview reads multiple verified revision and path pairs in one local Git process."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_read import CodeReadRange
from server.code.app import read
from server.code.domain.git_blob import blob_sha

pytestmark = pytest.mark.asyncio

_FIRST = b"def original():\r\n    return 17\n"
_NEXT = b"def changed():\n    return 19\n"
_LAST = b"third = 3\n"
_BIG = b"x" * 300_000


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    tmp_path = tmp_path / "mirror"
    tmp_path.mkdir()

    def git(*args: str, data: bytes | None = None) -> str:
        return (
            subprocess.run(
                ["git", *args], cwd=tmp_path, input=data, capture_output=True, check=True
            )
            .stdout.decode()
            .strip()
        )

    git("init", "--bare", "--quiet")
    changes = bytearray()
    for n, body in enumerate((_FIRST, _NEXT), 1):
        changes += (
            f"commit refs/heads/main\ncommitter Fixture <fixture@example.invalid> {n} +0000\n"
            "data 1\nt\n"
        ).encode()
        for path, raw in (("a.py", body), ("b.py", _NEXT), ("with space.py", _LAST), ("big", _BIG)):
            changes += f"M 100644 inline src/{path}\ndata {len(raw)}\n".encode() + raw + b"\n"
        changes += b"\n"
    git("fast-import", "--quiet", data=bytes(changes))
    old, head = git("rev-parse", "main^"), git("rev-parse", "main")
    files = {}
    for name, body in (
        ("a.py", _FIRST),
        ("b.py", _NEXT),
        ("with space.py", _LAST),
        ("big", _BIG),
        ("missing file.py", _LAST),
    ):
        files["src/" + name] = dict(
            indexed_commit=old if name == "a.py" else head,
            blob_sha=blob_sha(body),
            loc=body.count(b"\n") or 1,
            index_error="",
            lang="python",
            chunk_count=1,
        )
    repo = SimpleNamespace(file_rows_for_paths=AsyncMock(return_value=files))
    cfg = SimpleNamespace(path_prefixes=("src/",))
    monkeypatch.setattr(read, "repo_for_namespace", lambda *_: cfg)
    monkeypatch.setattr(read, "present_dir", AsyncMock(return_value=str(tmp_path)))
    spawn = asyncio.create_subprocess_exec
    children = []

    async def counted(*args, **kw):
        child = await spawn(*args, **kw)
        children.append(
            (
                args,
                {k: kw["env"].get(k) for k in ("GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL")},
                child,
            )
        )
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", counted)
    return SimpleNamespace(repo=repo, files=files, children=children, head=head, old=old)


async def _fill(mirror, paths, cap=2_000_000, reader=None):
    rows = [CodeReadRange(path=p, start_line=1, end_line=1, status="not_indexed") for p in paths]
    extents = {p: (1, None) for p in paths}
    spent = await read.fill_verified_ranges(
        mirror.repo,
        "org",
        "ns",
        rows,
        max_source_bytes=cap,
        indexed_extents=extents,
        preview_reader=reader,
    )
    return spent, [r.windows[0].text if r.windows else None for r in rows]


async def test_preview_shares_one_git_process_across_paths_and_revisions(mirror):
    paths = ["src/a.py", "src/b.py", "src/with space.py"]
    spent, lines = await _fill(mirror, paths)
    assert lines == ["def original():\r\n", "def changed():\n", "third = 3\n"]
    assert spent == len(_FIRST + _NEXT + _LAST)
    mirror.repo.file_rows_for_paths.assert_awaited_once_with("org", "ns", paths)
    assert len(mirror.children) == 1
    args, env, child = mirror.children[0]
    assert args[-2:] == ("cat-file", "--batch") and child.returncode == 0
    assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_ALLOW_PROTOCOL"] == ""


async def test_preview_batch_keeps_missing_files_and_bad_hashes_out_of_other_reads(mirror):
    mirror.files["src/a.py"]["blob_sha"] = blob_sha(_NEXT)
    spent, lines = await _fill(mirror, ["src/missing file.py", "src/a.py", "src/b.py"])
    assert lines == [None, None, "def changed():\n"]
    assert spent == len(_FIRST + _NEXT)
    assert len(mirror.children) == 1


async def test_preview_refuses_non_commit_revisions_before_reading_any_git_input(mirror):
    mirror.files["src/a.py"]["indexed_commit"] = "main"
    mirror.files["src/b.py"]["indexed_commit"] = mirror.head + "\nHEAD"
    spent, lines = await _fill(mirror, ["src/a.py", "src/b.py", "private/a.py"])
    assert lines == [None, None, None]
    assert spent == 0 and not mirror.children


async def test_preview_oversize_keeps_byte_debt_before_the_next_file(mirror):
    head = read.gitrepo.OVERSIZE_HEAD_BYTES
    paths = ["src/big", "src/a.py", "src/b.py"]
    spent, lines = await _fill(mirror, paths, cap=head * 2)
    assert lines == [None, "def original():\r\n", None]
    assert spent == head + len(_FIRST)
    assert all(child.returncode is not None for _, _, child in mirror.children)


async def test_preview_cancellation_reaps_the_shared_reader(mirror, monkeypatch):
    entered = asyncio.Event()
    original = asyncio.StreamReader.readline
    headers = 0

    async def stall_second(reader):
        nonlocal headers
        headers += 1
        if headers == 2:
            entered.set()
            await asyncio.Event().wait()
        return await original(reader)

    monkeypatch.setattr(asyncio.StreamReader, "readline", stall_second)
    task = asyncio.create_task(_fill(mirror, ["src/a.py", "src/b.py"]))
    try:
        await asyncio.wait_for(entered.wait(), 10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(mirror.children) == 1
    assert mirror.children[0][2].returncode is not None


async def test_preview_starts_git_while_file_rows_are_pending(mirror, monkeypatch):
    events = []
    ready = asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    send = asyncio.StreamWriter.write

    async def rows(*_):
        await asyncio.wait_for(ready.wait(), 10)
        events.append("rows")
        return mirror.files

    async def start(*args, **kwargs):
        events.append("start")
        ready.set()
        return await spawn(*args, **kwargs)

    def request(stream, data):
        events.append("request")
        return send(stream, data)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(asyncio.StreamWriter, "write", request)
    mirror.repo.file_rows_for_paths.side_effect = rows
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        spent, lines = await _fill(mirror, ["src/a.py", "src/b.py"], reader=reader)
    assert events == ["start", "rows", "request", "request"]
    assert spent == len(_FIRST + _NEXT)
    assert lines == ["def original():\r\n", "def changed():\n"]
    assert len(mirror.children) == 1 and mirror.children[0][2].returncode == 0


@pytest.mark.parametrize("ending", ["empty", "refused", "cancelled"])
async def test_preview_discards_an_idle_reader_without_sending_a_path(mirror, monkeypatch, ending):
    running = asyncio.Event()
    send = AsyncMock(side_effect=AssertionError("no path before verification"))
    monkeypatch.setattr(read.gitrepo.LocalBlobBatch, "read", send)

    async def query():
        async with read.prepare_preview("org", "ns", enabled=True) as reader:
            assert reader is not None and await reader
            if ending == "cancelled":
                running.set()
                await asyncio.Event().wait()
            elif ending == "refused":
                mirror.repo.file_rows_for_paths.side_effect = PermissionError
                await _fill(mirror, ["src/a.py"], reader=reader)

    if ending == "refused":
        with pytest.raises(PermissionError):
            await query()
    elif ending == "cancelled":
        task = asyncio.create_task(query())
        try:
            await asyncio.wait_for(running.wait(), 10)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        await query()
    assert len(mirror.children) == 1 and mirror.children[0][2].returncode is not None
    send.assert_not_awaited()


async def test_preview_rechecks_the_mirror_and_ranked_extent_before_reusing_git(mirror):
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        assert reader is not None and await reader
        mirror.files["src/a.py"]["index_error"] = "failed"
        assert await _fill(mirror, ["src/a.py"], reader=reader) == (0, [None])
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        assert reader is not None and await reader
        read.present_dir.return_value = ""
        assert await _fill(mirror, ["src/b.py"], reader=reader) == (0, [None])
    assert len(mirror.children) == 2
    assert all(child.returncode is not None for _, _, child in mirror.children)


@pytest.mark.parametrize("case", ["match", "bad_hash", "shadow", "scoped", "external"])
async def test_ranked_module_verification_checks_the_file_before_using_a_reader(
    mirror, monkeypatch, case
):
    from server.code.app.search import public_import
    from tests.unit.test_code_related_methods import _state

    cfg = SimpleNamespace(path_prefixes=("",))
    monkeypatch.setattr(public_import, "repo_for_namespace", lambda *_: cfg)
    monkeypatch.setattr(public_import, "present_dir", read.present_dir)
    path = "src/a.py"
    files = {path: mirror.files[path]}
    mirror.repo.file_rows_for_paths.return_value = files
    mirror.repo.get_state = AsyncMock(return_value=mirror.old)
    st = _state()
    source = public_import.RankedSources(
        set(),
        {path},
        {"src/b.py"},
        lambda texts: "original" if texts[path] == _FIRST.decode() else None,
    )
    events = []
    write = asyncio.StreamWriter.write

    def record(stream, data):
        events.append(data)
        return write(stream, data)

    monkeypatch.setattr(asyncio.StreamWriter, "write", record)
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        assert reader is not None and await reader
        assert not events
        st.result.preview_reader = reader
        if case == "bad_hash":
            files[path]["blob_sha"] = blob_sha(_NEXT)
        elif case == "shadow":
            files["src/b.py"] = mirror.files["src/b.py"]
        elif case == "scoped":
            cfg.path_prefixes = ("src/",)
        elif case == "external":
            cfg.indexer = "external"
        result = await public_import._ranked_export(mirror.repo, "org", "ns", st, source)
        assert result == ("original" if case == "match" else None)
        assert st.result.preview_reader is None
    assert len(events) == int(case in ("match", "bad_hash"))
    assert len(mirror.children) == 1 and mirror.children[0][2].returncode is not None


async def test_preview_uses_on_demand_reader_if_early_start_fails(mirror, monkeypatch):
    spawn = asyncio.create_subprocess_exec
    starts = 0

    async def retry(*args, **kwargs):
        nonlocal starts
        starts += 1
        if starts == 1:
            raise OSError("unavailable")
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", retry)
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        spent, lines = await _fill(mirror, ["src/a.py"], reader=reader)
    assert spent == len(_FIRST) and lines == ["def original():\r\n"]
    assert starts == 2 and len(mirror.children) == 1 and mirror.children[0][2].returncode == 0


async def test_preview_rejects_a_replaced_mirror_even_at_the_same_path(mirror):
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        assert reader is not None
        batch = await reader
        directory = Path(batch.git_dir)
        await asyncio.to_thread(directory.rename, directory.with_name("moved"))
        await asyncio.to_thread(directory.mkdir)
        _, lines = await _fill(mirror, ["src/a.py"], reader=reader)
    assert lines == [None]
    assert len(mirror.children) == 2
    assert all(child.returncode is not None for _, _, child in mirror.children)


async def test_preview_does_not_retry_a_denied_early_start(mirror, monkeypatch):
    spawn = AsyncMock(side_effect=PermissionError)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        with pytest.raises(PermissionError):
            await _fill(mirror, ["src/a.py"], reader=reader)
    spawn.assert_awaited_once()


async def test_preview_opens_a_fresh_reader_if_git_exits_during_the_mirror_check(
    mirror, monkeypatch
):
    async with read.prepare_preview("org", "ns", enabled=True) as reader:
        assert reader is not None
        batch = await reader
        child = batch.proc
        to_thread = asyncio.to_thread

        async def stop_before_stat(fn, *args, **kwargs):
            if fn is os.stat and args == (batch.git_dir,):
                child.stdin.close()
                await child.wait()
            return await to_thread(fn, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", stop_before_stat)
        spent, lines = await _fill(mirror, ["src/a.py"], reader=reader)
    assert lines == ["def original():\r\n"] and spent == len(_FIRST)
    assert len(mirror.children) == 2
    assert all(proc.returncode == 0 for _, _, proc in mirror.children)
