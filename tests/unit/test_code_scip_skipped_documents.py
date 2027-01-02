"""The server's side of a document the converter skipped: every tier's harness run logs
the first warnings and the count and carries the stop switch, and the apply marks the
files it skipped stale under its tier, until a later delta of that tier applies or
deletes them."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import compiler_tier, sandbox, scip_delta
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol

# a symbol each document holds: a document with none writes the record of an empty build
_SYM = ScipSymbol(qualified_name="f", line_start=1, line_end=2)


def _warning(path: str) -> str:
    return f"scip_to_delta: warning: skipped document {path!r}: DecodeError()"


def _job(envs: list[dict[str, str]], out: str):
    async def run_job(argv: list[str], **kw: object) -> sandbox.JobResult:
        envs.append(kw["env"])  # type: ignore[arg-type]
        return sandbox.JobResult(0, out.encode(), b"")

    return run_job


async def _harness(tmp_path: Path) -> tuple[int, str, Unmasked]:
    return await compiler_tier.run_harness(
        Path("run_python_delta.sh"), tmp_path, [], {"A": "1"}, out_dir=tmp_path, timeout_s=5
    )


@pytest.mark.asyncio
async def test_a_harness_run_logs_the_first_skipped_documents_and_the_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every compiler tier (C++, its full run, Python, TypeScript, Go) runs its harness
    through `run_harness`, so this is where the converter's warnings reach the log."""
    lines = [_warning(f"pkg/bad{i}.py") for i in range(7)]
    out = "\n".join([lines[0], "other line", *lines, "delta: 3 files, ..."]) + "\n"
    monkeypatch.setattr(compiler_tier, "run_job", _job([], out))
    with caplog.at_level(logging.WARNING, logger=compiler_tier.logger.name):
        rc, text, printed = await _harness(tmp_path)
    # the masked text is what the caller logs; the printed form is opaque by design
    assert (rc, text) == (0, out)
    assert isinstance(printed, Unmasked)
    assert [r.getMessage() for r in caplog.records] == [
        *(f"run_python_delta.sh: {line}" for line in lines[:5]),
        "run_python_delta.sh: 7 documents skipped in all",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_a_harness_run_carries_the_stop_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    envs: list[dict[str, str]] = []
    monkeypatch.setattr(compiler_tier, "run_job", _job(envs, ""))
    monkeypatch.setattr(compiler_tier.settings, "code_scip_stop_on_failed_document", stop)
    await _harness(tmp_path)
    assert envs == [{"A": "1", "SCIP_STOP_ON_FAILED_DOCUMENT": "1" if stop else "0"}]


@pytest.mark.asyncio
async def test_one_apply_marks_and_clears_its_tiers_files_in_one_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each skipped file the entry keeps is marked under the applying tier, whatever its
    suffix, and the mark of each file this delta applies or deletes is emptied, in one
    call. An out-of-scope or refused path is never marked: no delta would clear it."""
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    monkeypatch.setattr(scip_delta, "_indexable_prefixes", lambda *a: ("src/",))
    monkeypatch.setattr(
        scip_delta, "_path_refusal", lambda *a: lambda p: "denied" if p.endswith(".env.h") else ""
    )
    repo = AsyncMock()
    repo.scip_stale_marks.return_value = {"src/a.cpp", "src/gone.cpp", "src/other.cpp"}
    delta = ScipDelta(
        commit="c" * 40,
        files=[ScipFile(path="src/a.cpp", symbols=[_SYM])],
        deleted_files=["src/gone.cpp"],
        skipped_files=["src/bad.cpp", "src/k.cu", "contrib/x.cpp", "src/conf.env.h"],
    )
    await scip_delta.apply_delta(repo, "o", "n", delta, tier="clang")
    repo.scip_stale_marks.assert_awaited_once_with("o", "n", "clang")
    repo.set_state.assert_not_awaited()
    repo.set_states.assert_awaited_once_with(
        "o",
        "n",
        {
            "scip_stale:clang:src/bad.cpp": "c" * 40,
            "scip_stale:clang:src/k.cu": "c" * 40,
            "scip_stale:clang:src/a.cpp": "",
            "scip_stale:clang:src/gone.cpp": "",
            # deleted: a late delta reads it as this build's
            "scip_dropped:clang:src/gone.cpp": "c" * 40,
        },
    )


@pytest.mark.asyncio
async def test_missing_source_preserves_calls_until_the_next_complete_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_scip_invocation_sites import _delta, _index

    monkeypatch.setattr(scip_delta, "_indexable_prefixes", lambda *a: ())
    monkeypatch.setattr(scip_delta, "_path_refusal", lambda *a: lambda p: "")
    repo = AsyncMock()
    repo.supports_round_reads = True
    repo.live_symbols_for_paths.return_value = {}
    repo.scip_last_rows.return_value = {}
    repo.scip_newest_symbol.return_value = 0
    repo.chunk_spans_for_paths.return_value = {}
    repo.scip_stale_marks.return_value = set()
    live: dict[str, list[dict[str, Any]]] = {}
    marks: dict[str, str] = {}
    repo.live_edges_for_paths.return_value = live

    async def insert(table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_edges":
            live["main.py"] = [row for row in rows if not row["tombstoned_at"]]

    repo.insert_rows.side_effect = insert
    repo.set_states.side_effect = lambda org, ns, rows: marks.update(rows)

    async def apply(index: Any) -> scip_delta.ScipApplyStats:
        delta = ScipDelta.model_validate(_delta(tmp_path, index))
        return await scip_delta.apply_delta(repo, "o", "n", delta, tier="python")

    idx = _index(tmp_path, "py", "def target(): pass\ndef run(): target()\n")
    assert (await apply(idx)).edges_new == 1
    (call,) = live["main.py"]
    assert call["edge_kind"] == "calls"
    (tmp_path / "main.py").unlink()
    assert (await apply(idx)).edges_tombstoned == 0
    assert live["main.py"] == [call]
    assert marks == {"scip_stale:python:main.py": "a" * 40}

    repo.scip_stale_marks.return_value = {"main.py"}
    changed = _index(tmp_path, "py", "def target(): pass\ndef run(): pass\n")
    assert (await apply(changed)).edges_tombstoned == 1
    assert live["main.py"] == []
    assert marks == {"scip_stale:python:main.py": ""}


@pytest.mark.asyncio
async def test_a_mark_the_entry_no_longer_keeps_is_emptied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry's paths were narrowed and an exclude added after two files were marked:
    no apply of either file will come, so the next apply of the tier empties both marks
    rather than leaving the namespace's answers a `lower_bound` for good."""
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    monkeypatch.setattr(scip_delta, "_indexable_prefixes", lambda *a: ("src/",))
    monkeypatch.setattr(
        scip_delta, "_path_refusal", lambda *a: lambda p: "denied" if p.endswith(".env.h") else ""
    )
    repo = AsyncMock()
    repo.scip_stale_marks.return_value = {"vendor/old.cpp", "src/conf.env.h", "src/kept.cpp"}
    delta = ScipDelta(commit="c" * 40, files=[ScipFile(path="src/a.cpp", symbols=[_SYM])])
    await scip_delta.apply_delta(repo, "o", "n", delta, tier="clang")
    repo.set_states.assert_awaited_once_with(
        "o",
        "n",
        {"scip_stale:clang:src/conf.env.h": "", "scip_stale:clang:vendor/old.cpp": ""},
    )


@pytest.mark.asyncio
async def test_a_skipped_path_that_files_or_deleted_files_name_keeps_its_rows_and_is_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two documents of one path, one converted and one not: `files` holds the converted
    document's symbols only, so a key diff against it would tombstone what the failed
    document defined. A path in `deleted_files` that is also skipped is no deletion
    either. The apply leaves such a file's rows as they are and marks it."""
    apply_files = AsyncMock()
    monkeypatch.setattr(scip_delta, "_apply_files", apply_files)
    repo = AsyncMock()
    repo.scip_stale_marks.return_value = {"src/b.cpp", "src/gone.cpp"}
    delta = ScipDelta(
        commit="c" * 40,
        files=[
            ScipFile(path="src/both.cpp", symbols=[_SYM]),
            ScipFile(path="src/b.cpp", symbols=[_SYM]),
        ],
        deleted_files=["src/gone.cpp", "src/lost.cpp"],
        skipped_files=["src/both.cpp", "src/lost.cpp"],
    )
    await scip_delta.apply_delta(repo, "o", "n", delta, tier="clang")
    applied = [f.path for call in apply_files.await_args_list for f in call.args[4]]
    assert applied == ["src/b.cpp", "src/gone.cpp"]
    repo.set_states.assert_awaited_once_with(
        "o",
        "n",
        {
            "scip_stale:clang:src/both.cpp": "c" * 40,
            "scip_stale:clang:src/lost.cpp": "c" * 40,
            "scip_stale:clang:src/b.cpp": "",
            "scip_stale:clang:src/gone.cpp": "",
            # deleted: a late delta reads it as this build's
            "scip_dropped:clang:src/gone.cpp": "c" * 40,
        },
    )


@pytest.mark.asyncio
async def test_an_apply_that_marks_and_clears_nothing_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    repo = AsyncMock()
    repo.scip_stale_marks.return_value = {"src/other.cpp"}
    delta = ScipDelta(commit="c" * 40, files=[ScipFile(path="src/a.cpp", symbols=[_SYM])])
    await scip_delta.apply_delta(repo, "o", "n", delta, tier="clang")
    repo.set_states.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("document", ["empty", "deleted-with-rows", "deleted-with-none"])
async def test_an_empty_document_or_a_deletion_is_recorded_whether_its_file_holds_rows_or_not(
    monkeypatch: pytest.MonkeyPatch, document: str
) -> None:
    """A document with no symbol or edge writes no row, and the build records it as it does
    a deletion (`scip_dropped:`), so a late batch of an older commit leaves the file,
    with no read of the file's rows. A deletion is recorded where the file holds rows,
    which the apply retires, as a retirement is no record where the file's last row moved
    to another file (a merge can leave that row alone), and where it holds none, which
    the apply leaves out."""
    applied = AsyncMock()
    monkeypatch.setattr(scip_delta, "_apply_files", applied)
    repo = AsyncMock()
    repo.scip_stale_marks.return_value = set()
    repo.scip_rowed_paths.return_value = {"src/a.cpp"} if document == "deleted-with-rows" else set()
    if document == "empty":
        delta = ScipDelta(commit="c" * 40, files=[ScipFile(path="src/a.cpp")])
    else:
        delta = ScipDelta(commit="c" * 40, deleted_files=["src/a.cpp"])
    await scip_delta.apply_delta(repo, "o", "n", delta, tier="clang")
    if document == "empty":
        repo.scip_rowed_paths.assert_not_awaited()
    applies = [f.path for call in applied.await_args_list for f in call.args[4]]
    assert applies == ([] if document == "deleted-with-none" else ["src/a.cpp"])
    dropped = {"scip_dropped:clang:src/a.cpp": "c" * 40}
    repo.set_states.assert_awaited_once_with("o", "n", dropped)


class _State:
    """`code_index_state` as last writer wins, both applies' reads landing before
    either one's write."""

    def __init__(self, rows: dict[str, str]) -> None:
        self.rows = rows
        self.read = asyncio.Barrier(2)

    async def scip_rowed_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)  # every path holds rows: each deletion reaches the apply

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        prefix = f"scip_stale:{tier}:"
        marked = {k[len(prefix) :] for k, v in self.rows.items() if k.startswith(prefix) and v}
        await self.read.wait()
        return marked

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.rows.update(rows)


@pytest.mark.asyncio
async def test_a_cpp_delta_beside_a_python_one_keeps_the_python_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A C++ window lists every file it deleted, a `.py` one too; the Python tier's marks
    are not its own, so it neither reads nor writes them."""
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    state = _State({"scip_stale:python:pkg/a.py": "a" * 40})
    cpp = ScipDelta(
        commit="b" * 40,
        files=[ScipFile(path="src/x.cpp", symbols=[_SYM])],
        deleted_files=["pkg/a.py"],
    )
    py = ScipDelta(
        commit="c" * 40,
        files=[ScipFile(path="pkg/c.py", symbols=[_SYM])],
        skipped_files=["pkg/b.py"],
    )
    await asyncio.gather(
        scip_delta.apply_delta(state, "o", "n", cpp, tier="clang"),  # type: ignore[arg-type]
        scip_delta.apply_delta(state, "o", "n", py, tier="python"),  # type: ignore[arg-type]
    )
    assert state.rows == {
        "scip_stale:python:pkg/a.py": "a" * 40,
        "scip_stale:python:pkg/b.py": "c" * 40,
    }


class _Uploads:
    """`CodeRepo` for the apply worker: one complete pending batch holding `payload`."""

    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.statuses: list[str] = []
        self.marks: dict[str, str] = {}
        self.states: dict[str, str] = {}

    async def pending_scip_batches(self, **kw: object) -> list[dict[str, object]]:
        return [
            {
                "org": "o",
                "namespace": "n",
                "batch_id": "b1",
                "commit_sha": "c" * 40,
                "base_sha": "",
                "total_parts": 1,
                "producer": "scip_harness@ci",
                "created_at": None,
            }
        ]

    async def scip_parts(
        self, org: str, ns: str, batch_id: str, total: int
    ) -> list[dict[str, object]]:
        return [{"seq": 0, "payload": self.payload, "payload_hash": ""}]

    async def scip_part_hashes(
        self, batches: list[tuple[str, str, str]]
    ) -> list[dict[str, object]]:
        return await self.scip_parts(*batches[0], 1)

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> dict[str, object]:
        # read again after the parts
        return {**(await self.pending_scip_batches())[0], "status": "pending"}

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: object) -> None:
        self.statuses.append(f"{kw['status']}: {kw.get('error', '')}")

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        return set()

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.marks.update(rows)

    async def set_state(self, org: str, ns: str, key: str, value: str, **_: object) -> None:
        self.states[key] = value

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.states.get(key, "")

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, str] | None:
        return {"value": self.states[key], "detail": ""} if key in self.states else None


@pytest.mark.asyncio
@pytest.mark.parametrize("older", [True, False])
async def test_an_upload_that_skipped_a_document_waits_for_a_worker_that_marks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older: bool
) -> None:
    """Whichever build leads the workers applies an upload. Build N-1's worker applies
    version 1 only and ignores `skipped_files`, so a delta that lists one is version 2:
    under N-1 the batch fails and the watermark stays; under this build it applies and
    the file is marked stale."""
    import json

    from server.code.workers import scip_apply
    from tests.unit.test_scip_to_delta_skip import _bad_utf8_index, _converter

    delta = _converter().convert(
        str(_bad_utf8_index(tmp_path)), None, [], "c" * 40, "", source_root=""
    )
    assert delta["delta_version"] == 2
    repo = _Uploads(json.dumps(delta))
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    if older:
        monkeypatch.setattr(scip_delta, "UPLOAD_DELTA_VERSIONS", (1,))
    await scip_apply._run(scip_apply.CodeScipApplyResult())
    if older:
        assert repo.statuses == ["failed: VALIDATION_FAILED: unsupported delta_version 2"]
        assert repo.marks == {} and repo.states == {}
    else:
        assert repo.statuses == ["applied: "]
        assert repo.marks == {"scip_stale:clang:src/bad.cpp": "c" * 40}
        # named before its apply, and given up once it is recorded applied
        assert repo.states == {"scip_commit_applying": "", "scip_commit": "c" * 40}


def test_an_upload_applies_for_the_tier_whose_watermark_it_moves() -> None:
    from server.code.workers.scip_apply import tier_for

    producers = ("scip_harness@ci", "scip-python", "scip-typescript", "go", "scip-jvm")
    assert [tier_for(p) for p in producers] == ["clang", "python", "typescript", "go", "jvm"]
