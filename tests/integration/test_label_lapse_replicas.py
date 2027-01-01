"""A removal that lapses on replicated ClickHouse (`replicated_ch`): three replicas of one
shard (`three_replica_shape`), with a Loom server pinned to each replica.

A bot writes into `t` from `n`, which everyone in the org reads, through the server on
the first replica, and 100 ms later the owner revokes `everyone` on `n` there. The
write's removal entry is a waited insert, so a sequentially consistent read of the
summary on each replica returns it, or refuses while that replica lacks a part a quorum
of the others holds, and never answers without it. Within a watermark poll the server on
each replica withholds the row from the reader of `t` who cannot read `n`, its
statements on that replica testing the removals, and still serves it to the reader who
holds `n`. The recount's write of the entry with its count (`label_upkeep.rebuild_target`,
run in this process through the first replica, as the worker of a server there runs it)
reads back the same way on each replica.

Skips while the stack does not answer (`tests/integration/_replica_shapes.py`):

    docker compose -f dev/docker-compose.ch-replicas-3.yml up -d --wait
    LOOM_BASE_URL=... pytest tests/integration/test_label_lapse_replicas.py -m replicated_ch
    docker compose -f dev/docker-compose.ch-replicas-3.yml down -v
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import ExitStack, closing
from typing import Any

import pytest

from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._replica_shapes import ReplicaStack
from tests.integration._replicated_database import BOOT_S
from tests.integration._spawn import loom_server
from tests.integration.test_copy_rules_stored import post
from tests.integration.test_label_lapse import _MEMORY, _POLL_S, World, _at, _revoke, _world
from tests.integration.test_label_lapse_reads import _carried

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.slow,
    pytest.mark.lite_differs("replicated tables need a replicated cluster; Lite is one node"),
]

# The entry of `n` in `t`'s summary, read as the label state is: sequentially consistent.
_ENTRY = (
    "SELECT est_rows, cleared FROM loom.label_removals FINAL WHERE org = {org:String}"
    " AND namespace = {t:String} AND removed_namespace = {n:String}"
    " SETTINGS select_sequential_consistency = 1"
)
# What a sequentially consistent read on a replica behind the quorum answers.
_NOT_IN_QUORUM = "REPLICA_IS_NOT_IN_QUORUM"
_CAUGHT_UP_S = 60.0


@pytest.fixture(scope="module")
def servers(three_replica_shape: ReplicaStack) -> Iterator[tuple[str, ...]]:
    """A server that requires sign-in on each replica, the first replica's first."""
    stack = three_replica_shape
    with ExitStack() as running:
        yield tuple(
            running.enter_context(
                loom_server(
                    f"label-lapse-ch-{i + 1}",
                    {
                        **stack.env,
                        "LOOM_CH_PORT": str(port),
                        "LOOM_AUTH_REQUIRED": "true",
                    },
                    ready_timeout=BOOT_S,
                )
            )
            for i, port in enumerate(stack.ports)
        )


def _entry_on(stack: ReplicaStack, i: int, w: World) -> list[tuple[int, int]]:
    """`(est_rows, cleared)` of the entry of `n` in `t`'s summary, as the first answer of
    a sequentially consistent read on replica `i` holds it: a replica that lacks a part a
    quorum of the others holds refuses rather than answer without it."""
    answers: list[list[tuple[Any, ...]]] = []

    def answered() -> bool:
        try:
            answers.append(stack.query(i, _ENTRY, org=w.org, t=w.t, n=w.n))
        except Exception as e:  # only a replica behind the quorum may refuse; others re-raise
            if _NOT_IN_QUORUM not in str(e):
                raise
            return False
        return True

    wait_until(answered, max_wait=_CAUGHT_UP_S, description=f"a sequential read on ch-{i + 1}")
    return [(int(est), int(cleared)) for est, cleared in answers[0]]


def _rebuilt(stack: ReplicaStack, monkeypatch: pytest.MonkeyPatch, w: World) -> None:
    """`t`'s summary recounted (`label_upkeep.rebuild_target`) in this process through the
    first replica, configured as the server there is."""
    from server.core.ch import describe_cache_clear
    from server.memory.workers import label_upkeep
    from server.settings import settings

    env = stack.env
    for name, value in (
        ("ch_host", env["LOOM_CH_HOST"]),
        ("ch_port", stack.ports[0]),
        ("ch_user", env["LOOM_CH_USER"]),
        ("ch_password", env["LOOM_CH_PASSWORD"]),
        ("ch_database", env["LOOM_CH_DATABASE"]),
        ("ch_telemetry_database", env["LOOM_CH_TELEMETRY_DATABASE"]),
        ("ch_secure", False),
        ("storage_authority", "clickhouse"),
    ):
        monkeypatch.setattr(settings, name, value)
    describe_cache_clear()
    try:
        out = _in_process.run(lambda: label_upkeep.rebuild_target(w.org, w.t))
    finally:
        describe_cache_clear()
    assert out["entries"] == 1, out


def test_a_revoke_hides_the_row_through_every_replica(
    three_replica_shape: ReplicaStack,
    servers: tuple[str, ...],
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replica answers a sequential read of the summary without the entry
    the write or the recount stored through the first replica; when the server on a
    replica keeps serving the row to the reader of `t` who cannot read `n` past a
    watermark poll after the revoke, or reads it there without testing the removals; or
    when it hides the row from the reader who holds `n`."""
    stack = three_replica_shape
    with closing(stack.client(0)) as first:
        # Each server reads `t` before the write, so the summary it holds lacks the entry.
        w = _world(servers[0], mint_test_token, first, warm=servers)
    time.sleep(0.1)
    _revoke(w)
    for i in range(len(stack.ports)):
        assert [cleared for _, cleared in _entry_on(stack, i, w)] == [0], f"ch-{i + 1}"

    for i, base in enumerate(servers):
        wait_until(
            lambda base=base: not w.listed(w.lacking, base=base),
            max_wait=_POLL_S,
            description=f"the row hidden on ch-{i + 1}",
        )
        assert w.listed(w.holding, base=base)
        calls = {"memory.list": post(base, w.lacking, "memory.list", _at(w.org, w.t))}
        with closing(stack.client(i)) as replica:
            tested = _carried(replica, calls, _MEMORY)["memory.list"]
        assert any(tested), f"ch-{i + 1}: no statement tested the removals"

    _rebuilt(stack, monkeypatch, w)
    for i in range(len(stack.ports)):
        assert _entry_on(stack, i, w) == [(1, 0)], f"ch-{i + 1}"
