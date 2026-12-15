"""The member-lines prefetch is one read for every request that starts while it runs, so it
runs in a context of its own, not in the first request's: but never without protections.
It reads as the read-only reader under the caller-shaped ceilings, drawing the org's shared
quota bucket, whatever the request that started it was (an unshaped one, another subject's)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.store.index import content_store
from server.core import ch as ch_core


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    content_store._lines_reading.clear()
    yield
    content_store._lines_reading.clear()


async def _seen(start_in_block: bool) -> tuple[bool, str, dict[str, float]]:
    seen: list[tuple[bool, str, dict[str, float]]] = []

    class Ch:
        async def query_all(self, _sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            settings = ch_core.caller_shaped_ceilings() if ch_core.caller_shaped_var.get() else {}
            seen.append((ch_core.caller_shaped_var.get(), ch_core.quota_key_var.get(), settings))
            return []

    src = content_store.ChunkSource(org="o", namespace="code-b", store="crs-" + "c" * 24)
    ch_core.set_quota_key("o:alice")
    if start_in_block:
        with ch_core.caller_shaped():
            reading = content_store.prefetch_member_lines(Ch(), src)
    else:
        reading = content_store.prefetch_member_lines(Ch(), src)
    assert reading is not None
    await asyncio.shield(reading)
    return seen[0]


@pytest.mark.parametrize("start_in_block", [True, False])
async def test_the_shared_prefetch_reads_as_the_reader_under_the_ceilings_and_the_orgs_quota(
    start_in_block: bool,
) -> None:
    shaped, quota, ceilings = await _seen(start_in_block)
    assert shaped is True, "the read-only reader and the caller-shaped ceilings"
    assert quota == "o:", "the org's shared bucket, not the first request's subject"
    assert ceilings == ch_core.caller_shaped_ceilings()


async def test_the_shared_prefetch_is_tagged_so_its_queries_are_attributed() -> None:
    """The task's context is fresh, and its frames are all the store layer's, which the
    untagged-caller walk skips: without a tag of its own the statement would reach
    `system.query_log` with an empty `log_comment`."""
    comments: list[str] = []

    class Ch:
        async def query_all(self, _sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            comments.append(ch_core.query_settings().get("log_comment", ""))
            return []

    src = content_store.ChunkSource(org="o", namespace="code-b", store="crs-" + "c" * 24)
    with ch_core.query_tag("code.search"):
        reading = content_store.prefetch_member_lines(Ch(), src)
    assert reading is not None
    await asyncio.shield(reading)
    assert comments == ["code.prefetch_member_lines"]
