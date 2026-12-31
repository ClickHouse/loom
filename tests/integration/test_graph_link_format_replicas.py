"""A namespace's graph link format on two self-hosted replicas (`replicated_ch`): the
copy kept beside the links (`loom.graph_link_formats`) is on both replicas before the
namespace's first link is written, so a sequential read on the replica that did not take
the insert finds it.

    docker compose -f dev/docker-compose.ch-replicas-2.yml up -d --wait
    LOOM_BASE_URL=... pytest tests/integration/test_graph_link_format_replicas.py -m replicated_ch
    docker compose -f dev/docker-compose.ch-replicas-2.yml down -v
"""

from __future__ import annotations

import time

import pytest

from server.core.ch_writes import QUORUM_INSERT_TIMEOUT_MS
from server.memory.store import graph_projections
from tests.integration._eventually import wait_until
from tests.integration._op_calls import ok, post
from tests.integration._replica_shapes import ReplicaStack
from tests.integration._required_receipts import AGENT, token
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.lite_differs("two ClickHouse replicas; Lite is one node"),
]

NS = "graph"
_LINK_TABLES = (
    "entity_edge_memories",
    "entity_edge_rows",
    "entity_triple_memories",
    "entity_triple_rows",
)
_KEPT = (
    "SELECT DISTINCT format FROM {db}.graph_link_formats WHERE org = {{org:String}} "
    "AND namespace = {{ns:String}} SETTINGS select_sequential_consistency = 1"
)
# Longer than a quorum insert waits for its majority, and than its resends.
_REFUSED_S = QUORUM_INSERT_TIMEOUT_MS / 1000 + graph_projections._KEEP_WAIT_S + 2


def _links(shape: ReplicaStack, org: str) -> int:
    """The namespace's key links and row links, as the server's replica holds them."""
    counts = " + ".join(
        f"(SELECT count() FROM {shape.database}.{t} WHERE org = {{org:String}} "
        "AND namespace = {ns:String})"
        for t in _LINK_TABLES
    )
    [(n,)] = shape.query(0, f"SELECT {counts}", org=org, ns=NS)
    return int(n)


def _kept(shape: ReplicaStack, i: int, org: str) -> list[tuple[int, ...]]:
    return shape.query(i, _KEPT.format(db=shape.database), org=org, ns=NS)


def _set(shape: ReplicaStack, bearer: str, key: str, owner: str) -> None:
    body = {
        "namespace": NS,
        "agent": AGENT,
        "memory_key": key,
        "value": f"Report-builder is owned by the {owner}.",
        "entities": ["Report-builder", owner],
        "relations": [["Report-builder", "owned_by", owner]],
    }
    ok(post(shape.url, bearer, "memory.set", body))


def test_on_two_replicas_no_link_is_written_until_both_hold_the_namespaces_format(
    two_replica_shape: ReplicaStack,
) -> None:
    """Fails when the format is kept by an insert only its own replica waits for: the
    first link then lands while the other replica holds no format, and a read or a claim
    there, after a switch of the memory authority, finds the links and no format."""
    shape = two_replica_shape
    org = unique_org("format-replicas")
    bearer = token(org, NS, "sa:graph-writer", role="writer")
    table = f"{shape.database}.graph_link_formats"

    shape.command(1, f"SYSTEM STOP FETCHES {table}")
    try:
        _set(shape, bearer, "owner", "growth team")
        deadline = time.monotonic() + _REFUSED_S
        while time.monotonic() < deadline:
            assert _links(shape, org) == 0  # no majority holds the format
            time.sleep(0.5)
    finally:
        shape.command(1, f"SYSTEM START FETCHES {table}")

    # The next write claims again: the format reaches both replicas, then the links land.
    def linked() -> bool:
        _set(shape, bearer, f"owner-{time.monotonic_ns()}", "platform team")
        return _links(shape, org) > 0

    wait_until(linked, max_wait=120, interval=2, description="the namespace's first link")
    # The other replica holds the format the links were written under. Its read is refused
    # while it fetches a part a merge made, which is not a missing format.
    kept = wait_until(lambda: _kept(shape, 1, org), description="the format on the other replica")
    assert kept == [(graph_projections.LINK_FORMAT,)]
