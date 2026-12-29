"""The incoming edge read (`edges_for_symbols(direction="callers")`) answers from the
newest version of each call site. Its key filters run as PREWHERE ahead of FINAL, and
the tombstone, confidence and revision checks after it, so a site whose newest version
fails one of them stays out while an older version that passes sits in another part.

Each insert below is a part of its own. A background merge drops the superseded
versions in the parts it joins, and the reads must answer the same way; when the row
count after the reads shows such a merge, the case skips after its checks, since the
order of the filters and FINAL may have gone untested."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row
from server.core.ch import CHClient, query_tag
from server.core.datetimes import naive_utc_now
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.oldest_clickhouse,
    pytest.mark.usefixtures("ch_target_required"),
]

NS = "code-incoming-final"
OLD, NEW = "a" * 40, "b" * 40
HUB, TWO = "t-hub", "t-two"
# Sorts right after HUB, so its rows share HUB's granule: read by key, not returned.
NEIGHBOUR = "t-hub-x"


@asynccontextmanager
async def _client() -> AsyncIterator[CHClient]:
    client = CHClient()
    with query_tag("integration.code_incoming_edges_final"):
        try:
            await client.connect()
            yield client
        finally:
            await client.disconnect()


def _site(
    org: str, target: str, caller: str, path: str, line: int, version: int, **fields: Any
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "edge_kind": "calls",
        "from_qualified_name": f"pkg::{caller}",
        "to_qualified_name": f"pkg::{target}",
        "confidence": 1.0,
        "indexed_commit": OLD,
        "site_ranges": [(line, line + 1)],
        "namespace": NS,
        **fields,
    }
    return build_row(
        "code_edges",
        org=org,
        tier="scip",
        to_symbol_id=target,
        from_symbol_id=caller,
        path=path,
        line=line,
        version=version,
        **values,
    )


async def _write(repo: CodeRepo, org: str) -> int:
    """Three inserts, so three parts; returns the number of rows written."""
    gone = naive_utc_now()
    parts = [
        [
            _site(org, HUB, "a", "src/a.py", 10, 1, from_qualified_name="pkg::old_a"),
            _site(org, HUB, "b", "src/b.py", 20, 1),
            _site(org, HUB, "c", "src/c.py", 30, 1),
            _site(org, HUB, "d", "src/d.py", 40, 1),
            _site(org, HUB, "e", "tests/test_e.py", 50, 1),
            _site(org, HUB, "f", "src/f.py", 60, 1, edge_kind="reads"),
            _site(org, HUB, "g", "src/g.py", 70, 1),
            _site(org, TWO, "h", "src/h.py", 80, 1),
            _site(org, NEIGHBOUR, "x", "src/x.py", 90, 1),
        ],
        [
            _site(org, HUB, "a", "src/a.py", 10, 2, site_ranges=[(11, 12)]),
            _site(org, HUB, "b", "src/b.py", 20, 2, tombstoned_at=gone),
            _site(org, HUB, "c", "src/c.py", 30, 2, confidence=0.5),
            _site(org, HUB, "d", "src/d.py", 40, 2, tombstoned_at=gone),
            _site(org, HUB, "g", "src/g.py", 70, 2, indexed_commit=NEW),
        ],
        [
            _site(org, HUB, "d", "src/d.py", 40, 3, from_qualified_name="pkg::revived_d"),
            # The same site, newer and live, in another namespace.
            _site(org, HUB, "b", "src/b.py", 20, 9, namespace="elsewhere"),
        ],
    ]
    for rows in parts:
        await repo.insert_rows("code_edges", rows)
    return sum(len(rows) for rows in parts)


def _expected(
    target: str,
    caller: str,
    path: str,
    line: int,
    *,
    name: str = "",
    confidence: float = 1.0,
    commit: str = OLD,
    ranges: tuple[tuple[int, int], ...] = (),
) -> dict[str, Any]:
    return {
        "tier": "scip",
        "edge_kind": "calls",
        "to_symbol_id": target,
        "from_symbol_id": caller,
        "path": path,
        "line": line,
        "from_qualified_name": name or f"pkg::{caller}",
        "to_qualified_name": f"pkg::{target}",
        "confidence": confidence,
        "is_live": 1,
        "indexed_commit": commit,
        "site_ranges": list(ranges or ((line, line + 1),)),
    }


A = _expected(HUB, "a", "src/a.py", 10, ranges=((11, 12),))
C = _expected(HUB, "c", "src/c.py", 30, confidence=0.5)
D = _expected(HUB, "d", "src/d.py", 40, name="pkg::revived_d")
E = _expected(HUB, "e", "tests/test_e.py", 50)
G = _expected(HUB, "g", "src/g.py", 70, commit=NEW)
H = _expected(TWO, "h", "src/h.py", 80)


def _plain(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**r, "site_ranges": [tuple(s) for s in r["site_ranges"]]} for r in rows]


async def test_the_newest_version_of_each_site_answers_the_incoming_read() -> None:
    org = unique_org("incoming-final")
    async with _client() as client:
        repo = CodeRepo(client)
        written = await _write(repo, org)

        async def read(ids: list[str], **options: Any) -> list[dict[str, Any]]:
            options = {"min_confidence": 0.8, "limit": 100, **options}
            rows = await repo.edges_for_symbols(
                org, NS, ids, direction="callers", with_revision=True, with_sites=True, **options
            )
            return _plain(rows)

        # b's newest version is tombstoned, c's is below the floor, f reads, and the
        # neighbour's row is outside the IN list; the other namespace's b stays there.
        assert await read([HUB, TWO, "t-none"]) == [A, D, G, H, E]
        assert await read([HUB, TWO], min_confidence=0.0) == [A, D, G, H, E, C]
        assert await read([HUB], limit=1) == [A]
        assert await read([HUB], per_match=2) == [A, D]
        assert await read([HUB], tests_only=True) == [E]
        assert await read([HUB], production_only=True) == [A, D, G]
        assert await read([HUB], outside=("src/d.py", "tests/")) == [A, G]
        # g's first version was at OLD; its newest is at NEW.
        assert await read([HUB, TWO], caller_revision=OLD) == [A, D, H, E]
        assert await read([HUB], caller_revision=NEW) == [G]

        # Merging two of the three parts drops a superseded version, so every row still
        # there after the reads means every read saw every version.
        row = await client.query_one(
            "SELECT count() AS n FROM loom.code_edges WHERE org = {org:String}", {"org": org}
        )
        assert row is not None  # an aggregate with no GROUP BY answers one row
        left = int(row["n"])
        if left < written:
            pytest.skip(
                f"a merge joined two of the parts ({left} of {written} rows remained "
                "when counted after the reads)"
            )
