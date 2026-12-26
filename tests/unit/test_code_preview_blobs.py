"""A preview reads multiple verified revision and path pairs in one local Git process."""

from __future__ import annotations

import asyncio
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


async def _fill(mirror, paths, cap=2_000_000):
    rows = [CodeReadRange(path=p, start_line=1, end_line=1, status="not_indexed") for p in paths]
    extents = {p: (1, None) for p in paths}
    spent = await read.fill_verified_ranges(
        mirror.repo, "org", "ns", rows, max_source_bytes=cap, indexed_extents=extents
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
