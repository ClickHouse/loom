"""A Go upload is a batch per module the producer built, so before a batch moves
`scip_commit_go` the apply worker marks stale the Go files that read stale against it,
hold compiler rows and are not in the batch: a module the producer skipped keeps reading
stale until its own delta applies."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import scip_delta
from server.code.app.index.scip_delta import ScipDelta, ScipFile
from server.code.domain.index.compiler_tiers import SUFFIXES
from server.code.workers import scip_apply

C = "c" * 40
_WRITTEN = ["a/x.go", "a/new.go", "b/y.go", "b/gone.go", "b/bad.go", "web/app.ts"]


class _Uploads:
    """`CodeRepo` for the apply worker: complete pending batches of `producer`, one
    namespace. A read sees the marks this pass wrote only with sequential consistency,
    as a replica that has not caught up would answer it."""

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
        self.rows = rows  # the paths holding compiler rows
        self.replicated: dict[str, str] = {}  # marks every read sees
        self.marks: dict[str, str] = {}
        self.writes: list[tuple[str, Any]] = []
        self.consistent: dict[str, list[bool]] = {}  # per read, whether it saw its writes
        self.statuses: list[str] = []

    def _read(self, name: str) -> bool:
        from server.core.ch import sequential_reads_active

        self.consistent.setdefault(name, []).append(sequential_reads_active())
        return sequential_reads_active()

    async def pending_scip_batches(self, **kw: object) -> list[dict[str, object]]:
        row = {"org": "o", "namespace": "n", "commit_sha": C, "base_sha": "", "total_parts": 1}
        return [
            {**row, "batch_id": b, "producer": self.producer, "created_at": None}
            for b in self.payloads
        ]

    async def scip_parts(self, org: str, ns: str, batch_id: str) -> list[dict[str, object]]:
        return [{"seq": 0, "payload": self.payloads[batch_id], "payload_hash": ""}]

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: object) -> None:
        self.statuses.append(str(kw["status"]))

    async def paths_written_after(
        self, org: str, ns: str, key: str, suffixes: tuple[str, ...]
    ) -> list[str]:
        self._read("written")
        assert (key, suffixes) == ("scip_commit_go", SUFFIXES["go"])
        return [p for p in self.written if p.lower().endswith(suffixes)]

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        self._read("covered")
        return set(paths) & self.rows

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        marks = self.marks if self._read("marks") else self.replicated
        prefix = f"scip_stale:{tier}:"
        return {k.removeprefix(prefix) for k, v in marks.items() if v and k.startswith(prefix)}

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.writes.append(("marks", rows))
        self.marks.update(rows)

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.writes.append((key, value))
        self.written = []  # no row is newer than the watermark just written


async def _run(monkeypatch: pytest.MonkeyPatch, repo: _Uploads) -> scip_apply.CodeScipApplyResult:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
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
    assert repo.consistent == {"marks": [True, True], "written": [True], "covered": [True]}


@pytest.mark.asyncio
async def test_the_next_batch_of_a_pass_ends_the_mark_the_one_before_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upload's module batches apply in one pass: `a`'s marks `b/y.go`, and `b`'s
    apply right after it reads that mark to end it."""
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


@pytest.mark.asyncio
async def test_a_failed_mark_fails_the_batch_and_keeps_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Uploads([_module_b()], rows={"a/x.go"})
    repo.set_states = AsyncMock(side_effect=TimeoutError("insert timed out"))  # type: ignore[method-assign]
    result = await _run(monkeypatch, repo)
    assert result.batches_failed == 1
    assert repo.statuses == ["failed"] and repo.writes == []
