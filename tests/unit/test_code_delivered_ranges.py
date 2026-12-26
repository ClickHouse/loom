"""Only verified lines that the caller still sees can break a search tie."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.code.api.models_search import CodeDeliveredRange, CodeSearchInput
from server.code.app import search_cursor, search_memo
from server.code.app.search import delivery
from server.code.app.search.handler import _search_trace_args
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.deadline import Budget
from server.code.domain.focus import covered_fraction
from server.code.domain.units import CodeUnit
from server.observability import degradations
from server.settings import settings

_HEAD, _BLOB = "a" * 40, "b" * 40
_QUERY = "how does quota enforcement work"
_HINT: dict[str, Any] = dict(
    path="src/quota.py", start_line=11, end_line=20, commit=_HEAD, blob_sha=_BLOB
)


@pytest.mark.parametrize(
    "change",
    [
        {"path": "../private.py"},
        {"path": "src//quota.py"},
        {"path": "/abs"},
        {"start_line": True},
        {"start_line": 0},
        {"end_line": 10},
        {"end_line": 2011},
        {"start_line": 2**32, "end_line": 2**32},
        {"commit": "a" * 12},
        {"blob_sha": ""},
        {"body": "never send source"},
    ],
)
def test_invalid_ranges(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CodeSearchInput(query=_QUERY, delivered_ranges=[_HINT | change])


def test_request_bound_and_coverage_union() -> None:
    with pytest.raises(ValidationError):
        CodeSearchInput(query=_QUERY, delivered_ranges=[_HINT] * 17)
    unit = CodeUnit(path="q", start_line=11, end_line=20)
    assert covered_fraction(unit, {(2, 13), (11, 14), (17, 17), (19, 32), (50, 51)}) == 0.7
    assert covered_fraction(CodeUnit(path="q"), {(1, 2)}) == 0


class _Repo:
    def __init__(self) -> None:
        self.reads: list[list[str]] = []
        self.head = _HEAD
        self.row = dict(blob_sha=_BLOB, indexed_commit="c" * 40, loc=20, index_error="")
        self.error: Exception | None = None
        self.move = False
        self.delay = 0.0

    async def get_state(self, org: str, ns: str, key: str) -> str:
        assert (org, ns, key) == ("o", "ns", "git_head")
        return self.head

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        assert (org, ns) == ("o", "ns")
        self.reads.append(paths)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        if self.move:
            self.head = "d" * 40
        return {_HINT["path"]: self.row}


async def _run(
    repo: _Repo,
    *hints: dict[str, Any],
    focus: list[str] | None = None,
    budget: Budget | None = None,
    score: float = 0.96,
    query: str = _QUERY,
) -> CodeSearchResult:
    result = CodeSearchResult(budget=budget)
    st = _SearchState(
        result, result.retrieval_work, "model", None, False, "hybrid", "hybrid", True, True
    )
    units = [
        CodeUnit(unit_id="a", path=_HINT["path"], start_line=11, end_line=20, score=1),
        CodeUnit(unit_id="b", path="other.py", start_line=1, end_line=8, score=score),
    ]
    ordered = await _order_window(
        repo,
        "o",
        "ns",
        st,
        units,
        query=query,
        top_k=1,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        focus_paths=focus,
        delivered_ranges=[CodeDeliveredRange(**h) for h in hints],
    )
    assert ordered == result.pool
    assert sorted((u.unit_id, u.score) for u in ordered) == [("a", 1), ("b", score)]
    return result


@pytest.fixture(autouse=True)
def _local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.code.app.shipments.external", lambda org, ns: False)
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)


@pytest.mark.asyncio
async def test_distinct_verified_lines_break_close_ties_and_reset() -> None:
    repo = _Repo()
    half = _HINT | {"end_line": 15}
    other = _HINT | {"path": "private/unknown.py"}
    partial = await _run(repo, half, half, other)
    assert partial.pool[0].unit_id == "a"
    assert partial.retrieval_work["delivered_ranges"] == 1
    moved = await _run(repo, half, _HINT | {"start_line": 15}, other)
    assert moved.pool[0].unit_id == "b"
    assert moved.retrieval_work["delivered_ranges"] == 2
    assert moved.retrieval_work["overlap_units"] == moved.retrieval_work["overlap_swaps"] == 1
    assert moved.delivery_head == _HEAD
    assert (await _run(repo)).pool[0].unit_id == "a"
    assert (await _run(repo, other)).pool[0].unit_id == "a"
    assert repo.reads == [[_HINT["path"]]] * 2


@pytest.mark.asyncio
async def test_precedence_and_protected_lookups() -> None:
    repo = _Repo()
    named = await _run(repo, _HINT, query="find src/quota.py")
    assert named.pool[0].unit_id == "a" and not repo.reads
    assert (await _run(repo, _HINT, score=0.95)).pool[0].unit_id == "a"
    assert (await _run(repo, _HINT, focus=[_HINT["path"]])).pool[0].unit_id == "a"
    active = await _run(repo, _HINT, focus=["other.py"])
    assert active.pool[0].unit_id == "b"
    assert active.retrieval_work["focus_swaps"] == 1
    assert active.retrieval_work["overlap_swaps"] == 0
    assert repo.reads == []


@pytest.mark.parametrize(
    "ask",
    [
        "re-read the quota",
        "check again",
        "inspect the file",
        "find quota()",
        "trace parse_quota",
        "find src/quota.py",
        "verify independently",
    ],
)
def test_explicit_reads_guard_the_original_question_and_report(ask: str) -> None:
    assert not delivery.eligible(ask, "")
    assert not delivery.eligible(_QUERY, ask)
    assert delivery.eligible(_QUERY, "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["head", "moving", "blob", "loc", "error", "partial", "unknown", "missing"]
)
async def test_expired_or_unverifiable_hints(case: str) -> None:
    repo = _Repo()
    if case == "head":
        repo.head = "f" * 40
    if case == "moving":
        repo.move = True
    if case == "blob":
        repo.row["blob_sha"] = "d" * 40
    if case == "loc":
        repo.row["loc"] = 19
    if case == "error":
        repo.row["index_error"] = "incomplete"
    if case == "partial":
        repo.error = RuntimeError("metadata unavailable")
    if case == "unknown":
        repo.row["indexed_commit"] = ""
    if case == "missing":
        repo.row.clear()
    with degradations.scoped():
        result = await _run(repo, _HINT)
        notes = degradations.current()
    assert result.pool[0].unit_id == "a"
    assert not result.retrieval_work.get("delivered_ranges")
    if case == "head":
        assert not repo.reads
    if case == "partial":
        assert notes == ["code_index: overlap_unavailable (RuntimeError)"]
    elif case == "moving":
        assert [n.split(" (")[0] for n in notes] == ["code_index: overlap_unavailable"]
    else:
        assert notes == []
    unavailable = case in ("partial", "moving")
    assert result.retrieval_work.get("overlap_unavailable") == (1 if unavailable else None)


@pytest.mark.asyncio
async def test_no_deadline_room_and_permission_refusal() -> None:
    repo = _Repo()
    with degradations.scoped():
        result = await _run(repo, _HINT, budget=Budget(1))
        notes = degradations.current()
    assert result.pool[0].unit_id == "a" and not repo.reads
    assert result.retrieval_work["overlap_unavailable"] == 1
    assert notes == [] and result.partial_reason.endswith(": visible ranges skipped")
    repo.error = PermissionError()
    with pytest.raises(PermissionError):
        await _run(repo, _HINT)


def test_no_memo_trace_or_cursor_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_search_memo_enabled", True)
    plain = CodeSearchInput(query=_QUERY)
    visible = CodeSearchInput(query=_QUERY, delivered_ranges=[_HINT])
    assert search_memo.enabled(plain) and not search_memo.enabled(visible)
    assert _search_trace_args(plain) == _search_trace_args(visible)

    def digest(inp: CodeSearchInput) -> str:
        return search_cursor.params_hash(inp, rerank="none", embedding_model="m")

    auth = SimpleNamespace(subject="caller", token_id="key")
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    scoped = digest(visible)
    assert scoped == digest(CodeSearchInput(query=_QUERY, delivered_ranges=[_HINT] * 2))
    assert scoped != digest(plain)
    assert scoped != digest(
        CodeSearchInput(query=_QUERY, delivered_ranges=[_HINT | {"start_line": 12}])
    )
    assert scoped != digest(visible.model_copy(update={"agent": "other"}))
    auth.subject = "another"
    assert scoped != digest(visible)


@pytest.mark.asyncio
async def test_a_slow_check_is_named_at_its_own_bound_and_cut_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo()
    repo.delay = 1.0
    monkeypatch.setattr(delivery, "_MAX_SECONDS", 0.02)
    with degradations.scoped():
        result = await _run(repo, _HINT)
        notes = degradations.current()
    assert result.pool[0].unit_id == "a" and repo.reads
    assert notes == ["code_index: overlap_unavailable (TimeoutError)"]
    assert not result.partial

    monkeypatch.setattr(delivery, "_MAX_SECONDS", 10.0)
    repo.reads.clear()
    with degradations.scoped():
        result = await _run(repo, _HINT, budget=Budget(delivery._PAGE_RESERVE_MS + 300))
        notes = degradations.current()
    assert result.pool[0].unit_id == "a" and repo.reads
    assert notes == [] and result.partial_reason.endswith(": visible ranges cut at the deadline")
