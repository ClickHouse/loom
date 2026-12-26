"""Required read receipts against a real server (`audit_reads_required`): while the receipt
table refuses every row, a read the setting covers answers 503 `read_receipts_unavailable`
and serves nothing, over HTTP and MCP, and a read it does not cover is served. The covered
reads of different callers share one part: ClickHouse keys an async-insert buffer by the
insert's settings, so a setting that differs between callers would write a part for each.
The table refuses rows through a CHECK constraint on the test's own ClickHouse, dropped
when the test ends."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from tests.integration._required_receipts import (
    SETTING,
    WINDOW_SETTING,
    mcp_refused,
    readers,
    refused,
    served,
    token,
)

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "covers every read of the deployment and refuses rows of its receipt table, which "
        "the tests of the parallel Lite run share"
    ),
]


@pytest.mark.usefixtures("refusing_receipts")
def test_each_value_refuses_the_reads_it_covers_while_their_receipts_cannot_be_stored(
    control_plane_url: str, receipts_required: Callable[[str, Any], None]
) -> None:
    """Fails when a covered read is answered while its receipts cannot be stored, when its
    refusal is not the retryable 503 or carries the item, or when a read the value does not
    cover is refused."""
    at = readers(control_plane_url, "receipts-required")
    served(at.get(at.bot))
    served(at.get(at.person))
    receipts_required(SETTING, "bots")
    refused(at.get(at.bot))
    served(at.get(at.person))
    receipts_required(SETTING, "all")
    refused(at.get(at.bot))
    refused(at.get(at.person))
    mcp_refused(at.mcp_get(at.person))


@pytest.mark.destructive
def test_covered_reads_of_different_callers_share_one_part(
    control_plane_url: str, receipts_required: Callable[[str, Any], None], ch_client: Any
) -> None:
    """Fails when the covered reads of different callers, sent together, are written in a
    part each: a setting of the commit's insert differs by caller. Merges of the receipt
    table stop for the test, so a merge cannot join the parts first."""
    at = readers(control_plane_url, "receipts-shared")
    subjects = [f"e{i}-{uuid.uuid4().hex[:6]}@example.com" for i in range(8)]
    callers = [token(at.org, at.namespace, subject) for subject in subjects]
    for caller in callers:  # each caller's first read warms what the server keeps of it
        served(at.get(caller))
    receipts_required(SETTING, "all")
    receipts_required(WINDOW_SETTING, 500)
    ids = [f"shared-{uuid.uuid4().hex[:12]}" for _ in callers]
    ch_client.command("SYSTEM STOP MERGES loom.read_receipts")
    try:
        with ThreadPoolExecutor(len(callers)) as pool:
            answers = list(pool.map(lambda c, i: at.get(c, request_id=i), callers, ids))
        for answer in answers:
            served(answer)
        [(rows, parts)] = ch_client.query(
            "SELECT count(), uniqExact(_part) FROM loom.read_receipts"
            " WHERE request_id IN {ids:Array(String)}",
            parameters={"ids": ids},
        ).result_rows
    finally:
        ch_client.command("SYSTEM START MERGES loom.read_receipts")
    # A read that reaches the server after the window closed opens a second one; a part
    # for each caller would be eight.
    assert rows == len(callers) and parts <= 2, (rows, parts)
