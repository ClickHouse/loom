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
    "name",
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


def _symbol(
    org: str, ns: str, symbol_id: str, doc: str, *, tier: str = "treesitter", path: str = "a/x.py"
) -> list[Any]:
    return [org, ns, tier, f"mod.{symbol_id}", symbol_id, symbol_id, "function", path, doc, None]


def _chunk(
    org: str,
    ns: str,
    path: str,
    start: int,
    text: str,
    symbol_ids: list[str],
    *,
    tombstoned_at: dt.datetime | None = None,
    kind: str = "function",
    embedded: bool = True,
) -> list[Any]:
    dim = settings.embedding_dim
    return [
        org,
        ns,
        "m",
        path,
        uuid.uuid4(),
        kind,
        start,
        start + 9,
        text,
        text,
        symbol_ids,
        [0.5] * dim,
        dim if embedded else 0,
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
            # documented, but with no embedded function chunk
            _symbol(org, ns, "outline", "Draw the outline of each class."),
            _symbol(org, ns, "stub", "Return the value of the stub."),
            # a test function is never a probe, so it must not use up the read's limit
            _symbol(org, ns, "check_sums", "Check that each row sums.", path="tests/test_sum.py"),
            _symbol(
                org, ns, "check_merge", "Check that two parts merge.", path="pkg/test_merge.py"
            ),
        ],
        column_names=_SYMBOL_COLUMNS,
    )
    ch_client.insert(
        "loom.code_chunks",
        [
            _chunk(org, ns, "a/sum.py", 1, "sum head", ["sum_rows"]),
            # A header split across pieces can share its start line with a continuation.
            _chunk(org, ns, "a/sum.py", 1, "# … continued from sum head\nsum tail", ["sum_rows"]),
            _chunk(org, ns, "a/sum.py", 80, "# … continued from sum head\nsum last", ["sum_rows"]),
            _chunk(org, ns, "a/merge.py", 1, "merge", ["merge_parts"]),
            _chunk(org, ns, "a/bare.py", 1, "bare", ["bare"]),
            # a nested function's chunk belongs to its own symbol, not to the documented outer one
            _chunk(org, ns, "a/nested.py", 1, "nested", ["bare", "merge_parts"]),
            _chunk(org, ns, "a/klass.py", 1, "klass", ["outline"], kind="class_skeleton"),
            _chunk(org, ns, "a/stub.py", 1, "stub", ["stub"], embedded=False),
            # A continuation is eligible as a distractor even when its opening piece
            # has no embedding and yields no positive.
            _chunk(org, ns, "a/stub.py", 1, "# … continued from stub\nstub tail", ["stub"]),
            _chunk(org, ns, "tests/test_sum.py", 1, "check", ["check_sums"]),
            _chunk(org, ns, "pkg/test_merge.py", 1, "check merge", ["check_merge"]),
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
    units = await CodeRepo().calibration_units(org, ns, "m", limit=10)
    pool = await CodeRepo().calibration_pool(org, ns, "m", limit=10)

    assert sorted((u["path"], u["context_text"], u["doc"], u["name"]) for u in units) == [
        ("a/merge.py", "merge", "Merge two parts.", "merge_parts"),
        ("a/sum.py", "sum head", "Sum each row.", "sum_rows"),
    ]
    assert sorted(p["path"] for p in pool) == [
        "a/bare.py",
        "a/merge.py",
        "a/nested.py",
        "a/stub.py",
        "a/sum.py",
        "a/sum.py",
        "a/sum.py",
        "pkg/test_merge.py",
        "tests/test_sum.py",
    ]
