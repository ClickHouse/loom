"""A staleness read for a round of long paths stays inside one ClickHouse form field.

`scip_stale_paths` binds the asked paths, each path's watermark key and, per path, a
mark under each of the five tiers: 1,400 strings for a 200-path round. ClickHouse
refuses a bound HTTP form field over `http_max_field_value_size` (128 KiB by default),
and the driver sends every parameter longer than 4 KiB as such a field, so an unbounded
read fails the whole statement — and what answers it falls open to "every asked path is
stale" for every walk of that size.

Measured on the round below, before the split: the path list renders 39,200 bytes and
the mark list 171,000.
"""

from __future__ import annotations

from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.code.domain.index.compiler_tiers import TIERS, path_watermark_key
from server.code.store.index import CodeRepo

# The server's refusal, and the budget the statement is written to: half of it, for the
# driver's quoting and a server configured lower (server/core/ch_params.py).
SERVER_FIELD_LIMIT = 128 * 1024
FIELD_BUDGET = 64 * 1024
ROUND = 200
PATH_BYTES = 192
# a suffix of each tier in turn, so the paths of one statement read different watermarks
ONE_SUFFIX_PER_TIER = (".cpp", ".ts", ".go", ".py", ".java")


def _path(i: int, width: int = PATH_BYTES) -> str:
    """A distinct path of exactly `width` bytes."""
    head, tail = f"src/mod{i:04d}/", f"{i:04d}{ONE_SUFFIX_PER_TIER[i % len(ONE_SUFFIX_PER_TIER)]}"
    return head + "d" * (width - len(head) - len(tail)) + tail


class _FieldBoundCH:
    """A ClickHouse that refuses a bound parameter past its field limit, as the HTTP
    interface does, and reports which of the paths a statement asked about are fresh.
    With `applying`, each tier's `applying_key` names an apply that wrote none of them."""

    def __init__(self, fresh: set[str], *, applying: bool = False) -> None:
        self.fresh = fresh
        self.applying = applying
        self.reads: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.reads.append(params)
        for name, value in params.items():
            size = len(format_bind_value(value).encode())
            if size > SERVER_FIELD_LIMIT:
                raise RuntimeError(f"Field value too long: {name} renders {size} bytes")
        if "keys" in params:  # the tiers' watermarks and `applying_key`s
            keys = [k for k in params["keys"] if k.endswith("_applying")] if self.applying else []
            return [
                {"state_key": k, "state_value": "pass:" + "b" * 40, "detail": "", "version": 1}
                for k in keys
            ]
        if "since" in params:  # what an apply wrote since its key: none of them
            return []
        asked = {str(p) for p in params.get("paths", [])}
        return [{"path": p} for p in sorted(asked & self.fresh)]


def _fields(ch: _FieldBoundCH, *, bound: str = "paths") -> list[dict[str, Any]]:
    """The statements that bound `bound`."""
    reads = [params for params in ch.reads if bound in params]
    assert reads, "the read issued no statement"
    return reads


@pytest.mark.asyncio
@pytest.mark.parametrize("applying", [False, True], ids=["moved", "apply-unmoved"])
async def test_a_round_of_long_paths_never_renders_a_field_past_the_bound(applying: bool) -> None:
    paths = [_path(i) for i in range(ROUND)]
    assert len(set(paths)) == ROUND
    assert all(len(p.encode()) == PATH_BYTES for p in paths)
    assert {path_watermark_key(p) for p in paths} == {t.watermark_key for t in TIERS}
    fresh = set(paths[::7])
    ch = _FieldBoundCH(fresh, applying=applying)

    stale = await CodeRepo(ch).scip_stale_paths("o", "n", paths)  # type: ignore[arg-type]

    assert stale == set(paths) - fresh, "every asked path is answered, fresh or stale"
    rechecked: set[str] = set()
    for params in (params for params in ch.reads if "since" in params):
        # a fresh path is read again against what the apply of its own tier wrote
        for name, value in params.items():
            assert len(format_bind_value(value).encode()) <= FIELD_BUDGET, name
        tiers = {path_watermark_key(p) for p in params["paths"]}
        assert len(tiers) == 1
        tier = next(t.producer for t in TIERS if t.watermark_key in tiers)
        assert params["marks"] == [f"scip_stale:{tier}:{p}" for p in params["paths"]]
        rechecked |= set(params["paths"])
    assert rechecked == (fresh if applying else set())
    seen: set[str] = set()
    for params in _fields(ch, bound="watermarks"):
        for name, value in params.items():
            assert len(format_bind_value(value).encode()) <= FIELD_BUDGET, name
        asked = {str(p) for p in params["paths"]}
        # The lists are one statement's: a path's key or mark cannot be bound apart from
        # the path, or this statement reads it against another tier, or fresh.
        assert params["watermarks"] == [path_watermark_key(p) for p in params["paths"]]
        assert {str(m) for m in params["marks"]} == {
            f"scip_stale:{t.producer}:{p}" for t in TIERS for p in asked
        }
        seen |= asked
    assert seen == set(paths)
    assert len(ch.reads) > 1, "one field cannot carry the round"


@pytest.mark.asyncio
async def test_a_covered_paths_round_never_renders_a_field_past_the_bound() -> None:
    # 340 bytes a path: the round still fits the server's field, and passes the budget
    # the coverage read is written to only when the list is cut.
    paths = [_path(i, 340) for i in range(ROUND)]
    assert all(len(p.encode()) == 340 for p in paths)
    ch = _FieldBoundCH(set(paths[::5]))

    covered = await CodeRepo(ch).scip_covered_paths("o", "n", paths)  # type: ignore[arg-type]

    assert covered == set(paths[::5])
    seen: set[str] = set()
    for params in _fields(ch):
        for name, value in params.items():
            assert len(format_bind_value(value).encode()) <= FIELD_BUDGET, name
        seen |= {str(p) for p in params["paths"]}
    assert seen == set(paths)


class _MarkWriteCH:
    """A ClickHouse that refuses a bound parameter past its field limit and answers a
    version read with a version past the newest row of the keys it binds."""

    def __init__(self) -> None:
        self.reads: list[dict[str, Any]] = []
        self.inserts: list[list[dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        for name, value in params.items():
            size = len(format_bind_value(value).encode())
            if size > SERVER_FIELD_LIMIT:
                raise RuntimeError(f"Field value too long: {name} renders {size} bytes")
        self.reads.append(params)
        return {"v": 1000 + len(self.reads)}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append([dict(row) for row in rows])


@pytest.mark.asyncio
async def test_a_whole_tree_of_marks_is_a_read_and_an_insert_a_group() -> None:
    """A converter bug can skip a whole tree: 2000 marks of 192-byte paths render 400 KB,
    so they go in groups that each fit one field, one version read and one insert a
    group, not one read a key. Every key is written once, at its group's version."""
    values = {f"scip_stale:clang:{_path(i)}": "c" * 40 for i in range(2000)}
    ch = _MarkWriteCH()

    await CodeRepo(ch).set_states("o", "n", values)  # type: ignore[arg-type]

    assert 1 < len(ch.reads) == len(ch.inserts) < len(values) // 100
    for read, rows in zip(ch.reads, ch.inserts, strict=True):
        assert len(format_bind_value(read["keys"]).encode()) <= FIELD_BUDGET
        assert [row["state_key"] for row in rows] == read["keys"]
    versions = [{row["version"] for row in rows} for rows in ch.inserts]
    assert versions == [{1000 + i} for i in range(1, len(ch.reads) + 1)]
    written = {row["state_key"]: row["state_value"] for rows in ch.inserts for row in rows}
    assert written == values


class _MarksCH:
    """A ClickHouse that refuses a bound parameter past its field limit, holds a compiler
    row for every asked path and a `window:` mark for each of `windowed`, and records the
    marks written."""

    def __init__(self, windowed: set[str]) -> None:
        self.windowed = windowed
        self.written: dict[str, str] = {}

    def _bound(self, params: dict[str, Any]) -> None:
        for name, value in params.items():
            size = len(format_bind_value(value).encode())
            if size > SERVER_FIELD_LIMIT:
                raise RuntimeError(f"Field value too long: {name} renders {size} bytes")

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        self._bound(params)
        if "keys" in params:
            return [
                {"state_key": k, "state_value": "window:" + "0" * 40 + ".." + "1" * 40}
                for k in params["keys"]
                if k.removeprefix("scip_stale:typescript:") in self.windowed
            ]
        return [{"path": p} for p in params.get("paths", [])]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self._bound(dict(params or {}))
        return None


@pytest.mark.asyncio
async def test_a_window_s_marks_are_read_in_parts_that_each_fit_a_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch past a window that changed a tsconfig marks every rowed file of its tier it
    does not list: thousands of long paths, whose marks in force it reads before it writes,
    in lists that each fit one form field. A file holding another window's mark is marked
    at the batch's commit."""
    from server.code.app.index import scip_delta

    paths = [_path(i).removesuffix(".cpp") + ".ts" for i in range(2_000)]
    ch = _MarksCH({paths[0]})
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    written: dict[str, str] = {}

    async def set_states(org: str, ns: str, values: dict[str, str]) -> None:
        written.update(values)

    monkeypatch.setattr(repo, "set_states", set_states)
    monkeypatch.setattr(scip_delta, "check_held", lambda: None)
    window = "window:" + "2" * 40 + ".." + "3" * 40
    unbuilt = scip_delta.Unbuilt(commit="4" * 40, reached=tuple((p, window) for p in paths))
    await scip_delta.mark_window_unbuilt(repo, "o", "n", "typescript", unbuilt)
    assert written[f"scip_stale:typescript:{paths[0]}"] == "4" * 40
    assert written[f"scip_stale:typescript:{paths[1]}"] == window
    assert len(written) == len(paths)
