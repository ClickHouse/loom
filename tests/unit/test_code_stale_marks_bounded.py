"""An incoming answer reads the namespace's stale marks with a bound: a pass that marked a
whole source tree costs one capped read, after a point read of the tiers' keys, not a
fetch of every marked path, and the answer is still a lower bound."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.packs import _envelope_line
from server.code.app.symbol.coverage import MARKS_UNREAD, _marked_stale
from server.code.app.symbol.graph import _stale_note
from server.code.domain.index.compiler_tiers import TIERS
from server.code.store.index import CodeRepo
from server.code.store.index.symbols import STALE_SAMPLE, STALE_SHOWN, UNMOVED_APPLY
from server.observability import degradations
from tests.unit.code_fixtures import RepairState

_MARKED_WHOLE = 5000


class _CH:
    """Answers the marks read as ClickHouse would: `marked` marks, as many as a full pass
    marks in a namespace by default, cut at the query's own LIMIT when it has one; and
    the read of the tiers' watermarks and keys, with a row naming an apply under every
    tier's `applying_key` when `applying` is set."""

    def __init__(
        self, *, fail: bool = False, marked: int = _MARKED_WHOLE, applying: bool = False
    ) -> None:
        self.fail = fail
        self.marked = marked
        self.applying = applying
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, dict(params or {})))
        if self.fail:
            raise RuntimeError("down")
        if "keys" in (params or {}):  # the tiers' watermarks and applying keys
            keys = [k for k in (params or {})["keys"] if k.endswith("_applying")]
            named = {"state_value": "pass:" + "b" * 40, "detail": "", "version": 1}
            return [{"state_key": k, **named} for k in keys] if self.applying else []
        rows = [{"path": f"src/f{i:05d}.cpp"} for i in range(self.marked)]
        if "LIMIT {limit:UInt32}" in sql:
            return rows[: int((params or {})["limit"])]
        return rows


class _PackRepo(RepairState, CodeRepo):
    async def call_misses_for_names(self, org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)


def _assert_bounded(ch: _CH) -> None:
    assert ch.reads
    for sql, params in ch.reads:
        if "keys" in params:  # a point read of the tiers' watermarks and applying keys
            assert len(params["keys"]) <= 2 * len(TIERS)
            continue
        assert "LIMIT {limit:UInt32}" in sql
        assert params["limit"] <= STALE_SAMPLE


@pytest.mark.asyncio
async def test_a_namespace_marked_whole_is_read_with_a_limit() -> None:
    ch = _CH()
    marked = await _marked_stale(CodeRepo(ch), "o", "n")  # type: ignore[arg-type]
    _assert_bounded(ch)
    # one more than the note names, so the note can tell that there are more
    assert len(marked) == STALE_SAMPLE == STALE_SHOWN + 1 == 4
    assert MARKS_UNREAD not in marked


@pytest.mark.asyncio
async def test_an_apply_its_move_did_not_follow_counts_as_one_entry_without_a_row_scan() -> None:
    """A tier's key names an apply: the sample counts it as one entry, which the callers
    note names apart from the files, from one point read of the keys before the marks
    read, which keeps its whole limit beside the entry, and reads no compiler row. A
    sample of one is the entry alone."""
    ch = _CH(marked=1, applying=True)
    marked = await _marked_stale(CodeRepo(ch), "o", "n")  # type: ignore[arg-type]
    assert marked == {"src/f00000.cpp", UNMOVED_APPLY}
    assert [("keys" in params) for _sql, params in ch.reads] == [True, False]
    assert ch.reads[1][1]["limit"] == STALE_SAMPLE
    _assert_bounded(ch)
    note = _stale_note(marked)
    assert "src/f00000.cpp" in note and UNMOVED_APPLY not in note
    assert "has not moved its watermark" in note
    one = _CH(applying=True)
    repo = CodeRepo(one)  # type: ignore[arg-type]
    assert await repo.scip_stale_sample("o", "n", limit=1) == {UNMOVED_APPLY}
    assert [("keys" in params) for _sql, params in one.reads] == [True]


@pytest.mark.asyncio
async def test_the_entry_of_an_unmoved_apply_leaves_the_note_its_marked_files_and_more() -> None:
    """The entry takes no mark's place: the note still names three marked files and says
    there are more."""
    marked = await _marked_stale(CodeRepo(_CH(applying=True)), "o", "n")  # type: ignore[arg-type]
    assert UNMOVED_APPLY in marked and len(marked - {UNMOVED_APPLY}) == STALE_SAMPLE
    assert ", ...)" in _stale_note(marked)


class _ClaimBetween(_CH):
    """A claim lands between the sample's two reads: the key named an apply at the first,
    and by the second the claim has marked its file and given the key up."""

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        rows = await super().query_all(sql, params)
        self.applying, self.marked = False, 1
        return rows


@pytest.mark.asyncio
async def test_a_claim_between_the_reads_leaves_the_sample_counting_the_apply() -> None:
    ch = _ClaimBetween(marked=0, applying=True)
    sample = await CodeRepo(ch).scip_stale_sample("o", "n")  # type: ignore[arg-type]
    assert sample == {UNMOVED_APPLY, "src/f00000.cpp"}


@pytest.mark.asyncio
async def test_the_pack_line_stays_a_lower_bound_over_a_bounded_read() -> None:
    ch = _CH()
    changed = [{"name": "f", "path": "src/a.cpp", "tier": "scip"}]
    line = await _envelope_line(_PackRepo(ch), "o", "n", changed)  # type: ignore[arg-type]
    _assert_bounded(ch)
    assert line == "callers below are lower_bound (scip_stale_files)"


@pytest.mark.asyncio
async def test_a_failed_read_still_counts_as_a_mark_and_is_named() -> None:
    ch = _CH(fail=True)
    degradations.begin()
    assert await _marked_stale(CodeRepo(ch), "o", "n") == {MARKS_UNREAD}  # type: ignore[arg-type]
    assert degradations.current() == ["code_index: stale_marks_unread (RuntimeError)"]
