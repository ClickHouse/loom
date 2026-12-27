"""`ordered_edges` sorts a complete edge read as `edges_for_symbols` does, so the rows of
some ids kept from a wider read and cut to a limit are the rows a read of those ids
alone returns: the compiler tier first, then by confidence, and every tie closed by the
names and ids in the bytes ClickHouse compares."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from server.code.store.index import CodeRepo
from server.code.store.index.edges import ordered_edges
from server.code.store.index.rows import build_row
from server.core.ch import CHClient, query_tag
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NS = "code-edge-order"
# Ties on tier, confidence, path and line fall to the names: on one path an upper-case name
# sorts before a lower-case one, on the other a non-ASCII one after a lower-case one
TARGETS = ["Zeta", "alpha", "émile", "beta"]


@asynccontextmanager
async def _repo() -> AsyncIterator[CodeRepo]:
    client = CHClient()
    with query_tag("integration.code_edge_order"):
        try:
            await client.connect()
            yield CodeRepo(client)
        finally:
            await client.disconnect()


def _rows(org: str) -> list[dict[str, object]]:
    rows = []
    for frm in ("a", "b", "c"):
        for n, to in enumerate(TARGETS):
            # a weaker parser row on an earlier line sorts after the stronger ones
            for tier, confidence, line in (
                ("treesitter", 1.0, 3),
                ("scip", 1.0, 3),
                ("treesitter", 0.6, 2),
            ):
                rows.append(
                    build_row(
                        "code_edges",
                        org=org,
                        namespace=NS,
                        tier=tier,
                        edge_kind="inherits",
                        from_symbol_id=frm,
                        to_symbol_id=f"{to}-{frm}",
                        path="pkg/base.py" if n < 2 else "pkg/mod.py",
                        line=line,
                        from_qualified_name=f"pkg.mod::{frm}",
                        to_qualified_name=f"pkg.mod::{to}",
                        confidence=confidence,
                    )
                )
    return rows


async def test_the_rows_of_some_ids_kept_from_a_wider_read_are_their_own_read() -> None:
    org = unique_org("edge-order")
    async with _repo() as repo:
        await repo.insert_rows("code_edges", _rows(org))

        async def read(ids: list[str], limit: int) -> list[dict[str, object]]:
            return await repo.edges_for_symbols(
                org, NS, ids, direction="callees", edge_kinds=["inherits"], limit=limit
            )

        wide = await read(["a", "b", "c"], 1000)
        assert len(wide) == 36
        assert ordered_edges(wide[::-1], 1000) == wide
        for ids in (["a"], ["a", "c"], ["c", "b"]):
            for limit in (1, 5, 13, 1000):
                kept = [r for r in wide if r["from_symbol_id"] in ids]
                assert ordered_edges(kept[::-1], limit) == await read(ids, limit)
