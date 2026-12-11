"""A Go upload is a batch per module the producer built, so before a batch moves
`scip_commit_go` the apply worker marks stale the Go files that read stale against it,
hold compiler rows and are not in the batch: a module the producer skipped keeps reading
stale until its own delta applies."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import scip_delta
from server.code.app.index.scip_delta import ScipDelta, ScipFile
from server.code.domain.index.compiler_tiers import SUFFIXES
from server.code.store.index import base as store_base
from server.code.workers import scip_apply
from server.core.ch import sequential_reads_active
from server.core.lease_writes import FenceUnavailableError

C = "c" * 40
_WRITTEN = ["a/x.go", "a/new.go", "b/y.go", "b/gone.go", "b/bad.go", "web/app.ts"]


class _Uploads:
    """`CodeRepo` for the apply worker: complete pending batches of `producer`, one
    namespace. A read sees the marks and the watermark this pass wrote only with
    sequential consistency, as a replica that has not caught up would answer it."""

    def __init__(
        self,
        batches: list[ScipDelta],
        producer: str = "go",
        *,
        rows: set[str],
        written: list[str] = _WRITTEN,
    ) -> None:
        self.payloads = {f"b{i}": d.model_dump_json() for i, d in enumerate(batches)}
        self.producer = producer
        self.written = written  # the fast tier's rows newer than the watermark
        self.written_before = written  # the same, against the watermark the pass found
        self.rows = rows  # the paths holding compiler rows
        self.replicated: dict[str, str] = {}  # marks every read sees
        self.marks: dict[str, str] = {}
        self.writes: list[tuple[str, Any]] = []
        self.stamps: list[datetime | None] = []  # each watermark's `updated_at`
        self.statuses: list[str] = []
        self.fences: list[list[tuple[str, str]]] = []  # each Go-rows fence taken
        self.fenced = False  # one is held now
        self.busy = False  # taking one fails, as when another holder keeps it
        self.calls: list[tuple[str, bool]] = []  # each call, and whether a fence was held

    @asynccontextmanager
    async def fence(
        self, namespaces: list[tuple[str, str]], **kw: object
    ) -> AsyncIterator[Callable[[bool], None]]:
        if self.busy:
            raise FenceUnavailableError("a previous leased write is still settling", kind="busy")
        self.fences.append(namespaces)
        self.fenced = True
        try:
            yield lambda _: None
        finally:
            self.fenced = False

    async def pending_scip_batches(self, **kw: object) -> list[dict[str, object]]:
        row = {"org": "o", "namespace": "n", "commit_sha": C, "base_sha": "", "total_parts": 1}
        return [
            {**row, "batch_id": b, "producer": self.producer, "created_at": None}
            for b in self.payloads
        ]

    async def scip_parts(self, org: str, ns: str, batch_id: str) -> list[dict[str, object]]:
        return [{"seq": 0, "payload": self.payloads[batch_id], "payload_hash": ""}]

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: object) -> None:
        self.calls.append((f"batch {kw['status']}", self.fenced))
        self.statuses.append(str(kw["status"]))

    async def paths_written_after(
        self, org: str, ns: str, key: str, suffixes: tuple[str, ...]
    ) -> list[str]:
        assert (key, suffixes) == ("scip_commit_go", SUFFIXES["go"])
        self.calls.append(("read", self.fenced))
        written = self.written if sequential_reads_active() else self.written_before
        return [p for p in written if p.lower().endswith(suffixes)]

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths) & self.rows

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        marks = self.marks if sequential_reads_active() else self.replicated
        prefix = f"scip_stale:{tier}:"
        return {k.removeprefix(prefix) for k, v in marks.items() if v and k.startswith(prefix)}

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.calls.append(("marks", self.fenced))
        self.writes.append(("marks", rows))
        self.marks.update(rows)

    async def set_state(
        self,
        org: str,
        ns: str,
        key: str,
        value: str,
        detail: str = "",
        *,
        updated_at: datetime | None = None,
    ) -> None:
        self.calls.append((key, self.fenced))
        self.writes.append((key, value))
        self.stamps.append(updated_at)
        self.written = []  # no row is newer than the watermark just written


async def _run(monkeypatch: pytest.MonkeyPatch, repo: _Uploads) -> scip_apply.CodeScipApplyResult:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(store_base, "go_rows_fence", repo.fence)
    monkeypatch.setattr(scip_delta, "_apply_files", AsyncMock())
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    return result


def _module_b(**kw: Any) -> ScipDelta:
    return ScipDelta(delta_version=2, commit=C, files=[ScipFile(path="b/y.go")], **kw)


@pytest.mark.asyncio
async def test_a_go_batch_marks_the_changed_files_with_rows_it_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b`'s batch holds `b/y.go`, deletes `b/gone.go` and skipped `b/bad.go`'s document;
    `a/new.go` has no compiler rows, `web/app.ts` is another tier's, and `a/x.go` is the
    one file left to mark, before the watermark moves."""
    delta = _module_b(deleted_files=["b/gone.go"], skipped_files=["b/bad.go"])
    repo = _Uploads([delta], rows={"a/x.go", "b/y.go", "b/gone.go", "b/bad.go", "web/app.ts"})
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [
        ("marks", {"scip_stale:go:b/bad.go": C}),  # the apply's own mark
        ("marks", {"scip_stale:go:a/x.go": C}),
        ("scip_commit_go", C),
    ]
    assert repo.statuses == ["applied"]


@pytest.mark.asyncio
async def test_the_next_batch_of_a_pass_ends_the_mark_the_one_before_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upload's module batches apply in one pass: `a`'s marks `b/y.go`, and `b`'s
    apply right after it reads that mark to end it. `b`'s mark read sees the watermark
    `a`'s batch wrote, or it would mark `a/x.go`, which `a`'s batch applied."""
    module_a = ScipDelta(commit=C, files=[ScipFile(path="a/x.go")])
    repo = _Uploads(
        [module_a, _module_b()], rows={"a/x.go", "b/y.go"}, written=["a/x.go", "b/y.go"]
    )
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [
        ("marks", {"scip_stale:go:b/y.go": C}),
        ("scip_commit_go", C),
        ("marks", {"scip_stale:go:b/y.go": ""}),
        ("scip_commit_go", C),
    ]


@pytest.mark.asyncio
async def test_a_go_batch_leaves_a_mark_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    repo.replicated = repo.marks = {"scip_stale:go:a/x.go": "d" * 40}
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes == [("scip_commit_go", C)]


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["scip-python", "scip-typescript", "scip_harness@ci"])
async def test_another_tiers_batch_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, producer: str
) -> None:
    """Those producers upload one batch for the tree, and a C++ or Python upload is a
    window: a file the fast tier wrote late is in no window, and a mark would outlive the
    change the tier already applied."""
    repo = _Uploads([ScipDelta(commit=C)], producer, rows={"a/x.go"})
    repo.paths_written_after = AsyncMock(side_effect=AssertionError("read"))  # type: ignore[method-assign]
    assert not (await _run(monkeypatch, repo)).errors
    assert [key for key, _ in repo.writes] == [scip_apply.watermark_key_for(producer)]
    assert repo.stamps == [None]  # stamped when written
    assert repo.fences == []


@pytest.mark.asyncio
async def test_a_go_batch_stamps_the_watermark_with_the_second_before_its_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Go row the fast tier stamps after the batch's fence, in the second the batch took
    it too, reads newer than the watermark the batch moves, however long the reads and the
    marks take."""
    now = [datetime(2026, 12, 1, 12, 0, 5)]
    repo = _Uploads([_module_b()], rows={"a/x.go"})

    def clock() -> datetime:
        repo.calls.append(("stamp", repo.fenced))
        return now[0]

    monkeypatch.setattr(scip_apply, "naive_utc_now_seconds", clock)
    read = repo.paths_written_after

    async def slow_read(*args: Any) -> list[str]:
        now[0] += timedelta(seconds=3)
        return await read(*args)

    repo.paths_written_after = slow_read  # type: ignore[method-assign]
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.writes[-1] == ("scip_commit_go", C)
    assert repo.stamps == [datetime(2026, 12, 1, 12, 0, 4)]
    assert repo.calls[0] == ("stamp", True)


@pytest.mark.asyncio
async def test_a_go_batch_holds_its_fence_from_the_stamp_to_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fast tier inserts a Go row under the same fence (`insert_rows`), so it lands
    before the marks read or is stamped after the watermark's second. The apply's own
    mark (a skipped document) is written before the fence, with the batch's rows."""
    repo = _Uploads([_module_b(skipped_files=["b/bad.go"])], rows={"a/x.go", "b/bad.go"})
    assert not (await _run(monkeypatch, repo)).errors
    assert repo.fences == [[("o", "n")]]
    assert repo.calls == [
        ("marks", False),  # apply_delta's mark of `b/bad.go`
        ("read", True),
        ("marks", True),
        ("batch applied", True),
        ("scip_commit_go", True),
    ]


@pytest.mark.asyncio
async def test_a_go_batch_whose_fence_is_held_stays_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fast-tier insert whose outcome is unknown keeps the fence until it can no longer
    land: the batch neither fails nor moves the watermark, and the next pass applies it."""
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    repo.busy = True
    result = await _run(monkeypatch, repo)
    assert not result.errors
    assert (result.batches_applied, result.batches_failed) == (0, 0)
    assert repo.statuses == [] and repo.writes == []


@pytest.mark.asyncio
async def test_a_failed_mark_fails_the_batch_and_keeps_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    repo.set_states = AsyncMock(side_effect=TimeoutError("insert timed out"))  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    assert result.batches_failed == 1
    assert repo.statuses == ["failed"] and repo.writes == []
