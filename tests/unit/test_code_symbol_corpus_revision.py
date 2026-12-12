"""Symbol publication hints fail closed and retry their dependent views."""

from unittest.mock import AsyncMock

import pytest

from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, {}, {"revision": None}])
async def test_unavailable_symbol_hint_is_not_an_empty_corpus(row):
    ch = AsyncMock()
    ch.query_one.return_value = row
    with pytest.raises(RuntimeError, match="unavailable"):
        await CodeRepo(ch).symbol_corpus_revision("org", "namespace")


@pytest.mark.asyncio
async def test_symbol_publication_pins_synchronous_view_retry_settings():
    ch = AsyncMock()
    row = build_row(
        "code_symbols",
        org="org",
        namespace="namespace",
        path="a.cpp",
        tier="scip",
        qualified_name="helper",
        symbol_id="helper",
        name="helper",
    )
    await CodeRepo(ch).insert_rows("code_symbols", [row])
    call = ch.insert.await_args
    assert call.args == ("loom.code_symbols", [row])
    assert call.kwargs["settings"] == {
        "async_insert": 0,
        "wait_for_async_insert": 1,
        "deduplicate_blocks_in_dependent_materialized_views": 1,
    }
