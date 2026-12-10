"""The cost of run.reliance with content on a namespace of many keys.

The namespace holds `LOOM_PAST_TIME_KEYS` keys (5,000 when unset) with ten versions each,
seeded as the list's scale test seeds them. One run holds a receipt of 200 of those keys:
half name the version and the hash of a past version, half the version alone. The test
reads the run with its content, checks that every item is served the text of that
version, and prints what each statement of one request read and the times of twenty
requests beside the budget (`pytest -s` shows them). The statements are asserted:
their number does not grow with the items, and the rows each reads are bounded by the
items, whatever the namespace holds. The time is printed and not asserted: it is the
machine's as much as the read's.
"""

from __future__ import annotations

import hashlib
import statistics
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest

from tests.integration.test_past_time_get import _now, _stamp
from tests.integration.test_past_time_list_scale import (
    AGENTS,
    KEYS,
    USERS,
    VERSIONS,
    _p95,
    _seed,
    client,  # noqa: F401
    me,  # noqa: F401
)
from tests.integration.test_run_as_served import _run_with

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

ITEMS = 200
# The version of each key the run was served: one the history holds below the head.
SERVED = 4
# The budget of a run of 200 items with content on 250,000 keys, at p95.
BUDGET_S = 0.3
REQUESTS = 20
# The most statements one request sends: the run, its receipts, then the ladder, the
# versions, the bounds and heads, the ledger and today's rows. They do not grow with
# the items, nor with the identities the items are filed under.
STATEMENTS = 12
# The most rows one statement reads for each item, whatever the namespace holds: the
# index granules around a key's versions, of 128 rows each in the memory tables, in
# each part that holds one. A statement that reads the namespace passes it on the
# brief's 250,000 keys, where the namespace holds 12,500 version rows an item.
ROWS_PER_ITEM = 8 * 128


def _text(k: int) -> str:
    return f"text {k} at version {SERVED}"


def _statements(ch: Any, org: str, since: Any) -> list[tuple[int, int, int, str]]:
    """What `system.query_log` recorded of each read statement the call sent for `org`
    from `since` on: the rows and bytes it read, its duration in milliseconds and the
    table it reads. The statements that read the content carry the call's tag and no
    request id, so the org and the time select them."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    return [
        (int(rows), int(size), int(ms), str(table))
        for rows, size, ms, table in ch.query(
            "SELECT read_rows, read_bytes, query_duration_ms,"
            " extract(query, 'FROM (loom\\\\.\\\\w+)') FROM system.query_log"
            " WHERE type = 'QueryFinish' AND query_kind = 'Select'"
            " AND startsWith(log_comment, 'run.reliance') AND position(query, {org:String}) > 0"
            " AND query_start_time_microseconds >= {since:DateTime64(6)}"
            " ORDER BY query_start_time_microseconds",
            parameters={"org": org, "since": since},
        ).result_rows
    ]


async def test_two_hundred_items_with_content_measured(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A run that was served 200 keys of the namespace answers the text of each in a
    fixed number of statements. Fails when an item is not served the version its
    receipt names or today's text beside it, when the answer is not complete, when
    the statements grow with the items or with the identities they are filed under, or
    when a statement reads more rows than the items account for. Prints the rows, the
    bytes and the time of each statement of one request, and the time of the requests
    beside the budget."""
    assert KEYS >= ITEMS
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    step = KEYS // ITEMS
    served = {f"key/{k:07d}": k for k in range(0, step * ITEMS, step)}
    identities = {(k % AGENTS, k % USERS) for k in served.values()}
    receipts = [
        (
            key,
            _stamp(base) + SERVED * 86_400_000_000_000 + k * 1000,
            # Every other receipt names no hash: the version alone finds its text.
            hashlib.sha256(_text(k).encode()).hexdigest() if i % 2 == 0 else "",
        )
        for i, (key, k) in enumerate(served.items())
    ]
    run = await _run_with(client, me, ch_client, receipts)
    body = {
        "org": me["org"],
        "namespace": me["namespace"],
        "run_id": run,
        "include_content": True,
    }

    times = []
    for _ in range(REQUESTS):
        started = time.monotonic()
        r = await client.post("/v1/run.reliance", json=body)
        times.append(time.monotonic() - started)
        assert r.status_code == 200, r.text
    since = ch_client.query("SELECT now64(6)").result_rows[0][0]
    r = await client.post("/v1/run.reliance", json=body)
    assert r.status_code == 200, r.text
    out = r.json()

    assert len(out["items"]) == ITEMS and out["coverage"]["complete"], out["coverage"]
    matches = {"hash": 0, "version": 0}
    for item in out["items"]:
        k = served[item["key"]]
        [revision] = item["revisions"]
        matches[revision["match"]] += 1
        assert revision["served"]["value"] == _text(k), item
        assert revision["served"]["since"] == "changed", item
        assert item["now"]["value"] == f"text {k} at version {VERSIONS - 1}", item
    assert matches == {"hash": ITEMS // 2, "version": ITEMS // 2}

    sent = _statements(ch_client, me["org"], since)
    print(
        f"\n{KEYS:,} keys, {KEYS * VERSIONS:,} version rows, {ITEMS} items with content"
        f" under {len(identities)} identities"
    )
    for rows, size, ms, table in sent:
        print(
            f"{table:<24} read_rows {rows:>10,}  read_bytes {size:>12,}  query_duration_ms {ms:>5}"
        )
    print(
        f"{len(sent)} statements  read_rows {sum(s[0] for s in sent):,}"
        f"  read_bytes {sum(s[1] for s in sent):,}"
        f"  query_duration_ms {sum(s[2] for s in sent)}"
    )
    print(
        f"request  median {statistics.median(times):.3f} s  p95 {_p95(times):.3f} s"
        f"  max {max(times):.3f} s  budget {BUDGET_S:.3f} s at p95"
    )
    assert len(sent) <= STATEMENTS, sent
    over = [s for s in sent if s[0] > ITEMS * ROWS_PER_ITEM]
    assert not over, f"a statement reads more than {ROWS_PER_ITEM} rows an item: {over}"
