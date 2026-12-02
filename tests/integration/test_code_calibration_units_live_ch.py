"""`code.calibrate` reads its documented units and its pool from real ClickHouse rows."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.settings import settings
from tests.integration._resources import unique_org

_SYMBOL_COLUMNS = [
    "org",
    "namespace",
    "tier",
    "qualified_name",
    "symbol_id",
    "kind",
    "path",
    "doc_comment",
    "tombstoned_at",
]
_CHUNK_COLUMNS = [
    "org",
    "namespace",
    "embedding_model",
    "path",
    "chunk_id",
    "kind",
    "start_line",
    "end_line",
    "content",
    "context_text",
    "symbol_ids",
    "embedding",
    "embedding_dim",
    "tombstoned_at",
]


def _symbol(org: str, ns: str, symbol_id: str, doc: str, *, tier: str = "treesitter") -> list[Any]:
    return [org, ns, tier, f"mod.{symbol_id}", symbol_id, "function", "a/x.py", doc, None]


def _chunk(
    org: str,
    ns: str,
    path: str,
    start: int,
    text: str,
    symbol_ids: list[str],
    *,
    tombstoned_at: dt.datetime | None = None,
) -> list[Any]:
    dim = settings.embedding_dim
    return [
        org,
        ns,
        "m",
        path,
        uuid.uuid4(),
        "function",
        start,
        start + 9,
        text,
        text,
        symbol_ids,
        [0.5] * dim,
        dim,
        tombstoned_at,
    ]


@pytest.mark.asyncio
async def test_calibration_units_read_documented_functions_from_real_rows(
    ch_client: Any,
) -> None:
    org, ns = unique_org("calib-units"), "units"
    ch_client.insert(
        "loom.code_symbols",
        [
            _symbol(org, ns, "sum_rows", "Sum each row."),
            _symbol(org, ns, "merge_parts", "Merge two parts."),
            _symbol(org, ns, "bare", ""),
            # another tier's row under the same id must not change the drawn doc
            _symbol(org, ns, "bare", "A doc only the SCIP tier carries.", tier="scip"),
        ],
        column_names=_SYMBOL_COLUMNS,
    )
    ch_client.insert(
        "loom.code_chunks",
        [
            _chunk(org, ns, "a/sum.py", 1, "sum head", ["sum_rows"]),
            _chunk(org, ns, "a/merge.py", 1, "merge", ["merge_parts"]),
            _chunk(org, ns, "a/bare.py", 1, "bare", ["bare"]),
            _chunk(
                org,
                ns,
                "a/gone.py",
                1,
                "gone",
                ["merge_parts"],
                tombstoned_at=dt.datetime(2026, 1, 1),
            ),
        ],
        column_names=_CHUNK_COLUMNS,
    )

    await get_client().connect()
    units, pool = await CodeRepo().calibration_units(org, ns, "m", documented=10, pool=10)

    assert sorted((u["path"], u["doc"]) for u in units) == [
        ("a/merge.py", "Merge two parts."),
        ("a/sum.py", "Sum each row."),
    ]
    assert sorted(p["path"] for p in pool) == ["a/bare.py", "a/merge.py", "a/sum.py"]
