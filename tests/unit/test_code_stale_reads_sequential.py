"""The compiler-tier freshness reads see a claim's or an apply's writes in order: each
read of `scip_stale_paths` and `scip_stale_sample` runs with sequential consistency, so a
replica behind the writer cannot hide the key that names an unmoved apply, the rows that
apply wrote, or the mark a claim wrote before it gave the key up."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.packs import _envelope_line
from server.code.domain.index.compiler_tiers import (
    applying_key,
    named_detail,
    watermark_key_for,
)
from server.code.store.index import CodeRepo
from server.core.ch import sequential_reads_active

_GO = watermark_key_for("go")
_OLD, _NEW = "a" * 40, "b" * 40
_VERSION = 1_800_000_000 * 10**9


class _Lagging:
    """A ClickHouse whose plain reads hit a replica behind the writer: one that has not
    seen `hidden`, the reads (`keys`, `since`, `marks`) a non-sequential statement answers
    as before the last writes. Every statement records whether it read sequentially."""

    def __init__(self, hidden: set[str], *, applying: bool = True) -> None:
        self.hidden = hidden
        self.applying = applying
        self.reads: list[tuple[dict[str, Any], bool]] = []

    def _behind(self, read: str) -> bool:
        return read in self.hidden and not sequential_reads_active()

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        params = dict(params or {})
        self.reads.append((params, sequential_reads_active()))
        if "keys" in params:  # the tiers' watermarks and applying keys
            rows = [{"state_key": _GO, "state_value": _OLD, "detail": "", "version": 1}]
            if self.applying and not self._behind("keys"):
                detail = named_detail(_NEW, None, "d0")
                key = applying_key(_GO)
                rows.append(
                    {"state_key": key, "state_value": "b0", "detail": detail, "version": _VERSION}
                )
            return [r for r in rows if r["state_key"] in params["keys"]]
        if "since" in params:  # what the unmoved apply wrote: an edge from svc/x.go
            if self._behind("since"):
                return []
            return [{"path": p} for p in params["paths"] if p == "svc/x.go"]
        if "watermarks" in params:  # svc/x.go's fast row is older than the Go watermark
            return [{"path": p} for p in params["paths"]]
        if "mark" in params:  # the claim marked src/f00000.cpp, then cleared the key
            return [] if self._behind("marks") else [{"path": "src/f00000.cpp"}]
        raise AssertionError(f"unexpected read: {sorted(params)}")


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", ["keys", "since"])
async def test_an_edge_of_an_unfinished_apply_reads_stale_from_a_lagging_replica(
    hidden: str,
) -> None:
    """`svc/x.go` has a fast row older than the Go watermark, and a stalled batch, which
    the Go tier's `applying_key` names, wrote an edge from it. A replica that has not seen
    the key, or the edge, still reads the file stale: every read is sequential."""
    ch = _Lagging({hidden})
    stale = await CodeRepo(ch).scip_stale_paths("o", "n", ["svc/x.go"])  # type: ignore[arg-type]
    assert stale == {"svc/x.go"}
    assert ch.reads and all(sequential for _params, sequential in ch.reads)


class _PackRepo(CodeRepo):
    async def call_misses_for_names(self, org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)


@pytest.mark.asyncio
async def test_a_sample_split_across_a_claim_still_sees_its_mark() -> None:
    """A claim marked `src/f00000.cpp` and cleared the key. The sample's first read sees
    the clear; its second, on a replica behind the mark, would see no mark either. Both
    reads are sequential, so the sample holds the mark and the pack line stays a lower
    bound."""
    ch = _Lagging({"marks"}, applying=False)
    sample = await CodeRepo(ch).scip_stale_sample("o", "n")  # type: ignore[arg-type]
    assert sample == {"src/f00000.cpp"}
    assert ch.reads and all(sequential for _params, sequential in ch.reads)
    changed = [{"name": "f", "path": "src/a.cpp", "tier": "scip"}]
    pack = _Lagging({"marks"}, applying=False)
    line = await _envelope_line(_PackRepo(pack), "o", "n", changed)  # type: ignore[arg-type]
    assert line == "callers below are lower_bound (scip_stale_files)"
