"""What a receipt table's replica layout means for required read receipts
(`audit_reads_required`), against real replicas (`replicated_ch`). On two self-hosted
replicas, storing `bots` answers a warning that names the layout, the refusal and the
remedy, the settings list shows it as a notice, and while one replica is stopped a bot's
read is refused with nothing served, at once, since ClickHouse refuses a quorum insert it
cannot form, and a person's read is served. On three replicas with one stopped, a bot's
read is served and its receipts are stored, and no notice shows."""

from __future__ import annotations

import time
from typing import Any

import pytest

from server.core.ch_writes import QUORUM_INSERT_TIMEOUT_MS
from tests.integration._replica_shapes import ReplicaShape
from tests.integration._required_receipts import (
    SETTING,
    clear_settings,
    operator,
    readers,
    receipts,
    refused,
    request_id,
    served,
    store_setting,
)

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.lite_differs("Replicated tables need a replicated cluster; Lite is one node"),
]


def _notices(shape: ReplicaShape) -> list[dict[str, Any]]:
    """The settings list's notices beside `SETTING`."""
    with operator(shape.url) as c:
        r = c.post("/v1/admin/settings.list", json={"prefix": SETTING})
    assert r.status_code == 200, r.text[:300]
    return [n for n in r.json()["notices"] if n["setting"] == SETTING]


def test_on_two_replicas_a_covered_read_is_refused_while_one_is_down(
    two_replica_shape: ReplicaShape,
) -> None:
    """Fails when the warning or the notice does not name the layout and the remedy, or
    when a bot's read is served, or refused only after the quorum wait, while one of two
    replicas is down."""
    shape = two_replica_shape
    at = readers(shape.url, "receipts-two")
    try:
        [warning] = store_setting(shape.url, SETTING, "bots").json()["warnings"]
        assert warning["code"] == "receipts_refused_while_replica_down"
        assert "two-replica" in warning["text"] and "third replica" in warning["text"]
        assert [n["text"] for n in _notices(shape)] == [warning["text"]]
        shape.stop(1)
        try:
            started = time.monotonic()
            refused(at.get(at.bot))
            assert time.monotonic() - started < QUORUM_INSERT_TIMEOUT_MS / 1000
            served(at.get(at.person))
        finally:
            shape.start(1)
    finally:
        clear_settings(shape.url)


def test_on_three_replicas_a_covered_read_is_served_while_one_is_down(
    three_replica_shape: ReplicaShape,
) -> None:
    """Fails when three replicas warn, or when a bot's read is refused, or leaves no
    receipt, while one of them is down."""
    shape = three_replica_shape
    at = readers(shape.url, "receipts-three")
    try:
        assert store_setting(shape.url, SETTING, "bots").json()["warnings"] == []
        assert _notices(shape) == []
        shape.stop(2)
        try:
            rid = request_id("three")
            served(at.get(at.bot, request_id=rid))
            client = shape.client(0)
            try:
                assert receipts(client, rid) == ["fact/launch"]
            finally:
                client.close()
        finally:
            shape.start(2)
    finally:
        clear_settings(shape.url)
