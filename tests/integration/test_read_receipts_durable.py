"""Required read receipts are stored before the reply (`audit_reads_required`). Under
`all`, a read's receipts are in the receipt table once its reply has arrived, so a server
killed right after the reply keeps them. Under `bots`, a bot's read is stored before its
reply and refused, with no item, while the table refuses rows, and a person's read is
served with its receipts queued after the answer. On two replicas (`replicated_ch`), the
receipts are on the other replica once the reply has arrived, so the loss of the disk of
the replica that took the insert keeps them."""

from __future__ import annotations

import dataclasses
import subprocess
from collections.abc import Callable
from typing import Any

import pytest

from tests.integration._eventually import wait_until
from tests.integration._replica_shapes import ReplicaStack
from tests.integration._required_receipts import (
    ALLOW,
    MEMORIES,
    REFUSE,
    SETTING,
    clear_settings,
    commit_settings,
    readers,
    receipts,
    refused,
    request_id,
    served,
    store_setting,
)
from tests.integration._spawn import loom_server

# What the commit's insert sends (`ch_writes.quorum_async_insert_settings`).
COMMIT = {
    "async_insert": "1",
    "wait_for_async_insert": "1",
    "async_insert_use_adaptive_busy_timeout": "0",
    "insert_quorum": "auto",
    "insert_quorum_parallel": "1",
}

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "covers every read of the deployment and refuses rows of its receipt table, which "
        "the tests of the parallel Lite run share"
    ),
]


@pytest.mark.recovery
def test_under_all_a_reads_receipts_survive_a_kill_right_after_its_reply(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a covered read's receipts are written after its reply: the server is
    killed once the reply has arrived, before a queued receipt could be sent."""
    at = readers(control_plane_url, "receipts-kill")
    rid = request_id("kill")
    processes: list[subprocess.Popen[bytes]] = []
    env = {"LOOM_AUDIT_READS_REQUIRED": "all"}
    with loom_server("required-receipts", env, processes=processes) as base:
        answer = dataclasses.replace(at, base=base).get_all(at.person, request_id=rid)
        processes[0].kill()
        processes[0].wait(timeout=30)
    assert answer.status_code == 200, answer.text[:300]
    results = answer.json()["results"]
    assert sorted(results) == sorted(MEMORIES), answer.text[:300]
    assert all(r["found"] for r in results.values()), answer.text[:300]
    assert receipts(ch_client, rid) == sorted(MEMORIES)


def test_under_bots_a_bots_receipts_are_stored_before_its_reply_and_a_persons_follow_it(
    control_plane_url: str, receipts_required: Callable[[str, Any], None], ch_client: Any
) -> None:
    """Fails when a bot's read is answered before its receipts are stored, when a person's
    read waits on its receipts or leaves none, or when a bot's read is served while its
    receipts cannot be stored."""
    at = readers(control_plane_url, "receipts-bots")
    receipts_required(SETTING, "bots")
    bots, persons = request_id("bot"), request_id("person")
    served(at.get(at.bot, request_id=bots))
    assert receipts(ch_client, bots) == ["fact/launch"]  # read at once: no wait for a send
    # One waited async insert of the request, under a majority quorum and a fixed wait.
    [sent] = commit_settings(ch_client, bots)
    assert {name: sent.get(name) for name in COMMIT} == COMMIT, sent
    served(at.get(at.person, request_id=persons))
    wait_until(
        lambda: receipts(ch_client, persons) == ["fact/launch"],
        max_wait=30,
        description="the person's queued receipt lands",
    )
    ch_client.command(REFUSE)
    try:
        refused(at.get(at.bot))
    finally:
        ch_client.command(ALLOW)


@pytest.mark.replicated_ch
def test_on_two_replicas_the_receipts_are_on_the_other_replica_once_the_reply_arrived(
    two_replica_shape: ReplicaStack,
) -> None:
    """Fails when a covered read is answered before both replicas hold its receipts: once
    the replica that took the insert (the server's) is stopped, the other must still hold
    every receipt, as it would after that replica's disk is lost."""
    shape = two_replica_shape
    at = readers(shape.url, "receipts-replicas")
    rid = request_id("replicas")
    store_setting(shape.url, SETTING, "all")
    try:
        answer = at.get_all(at.person, request_id=rid)
    finally:
        clear_settings(shape.url)
    assert answer.status_code == 200, answer.text[:300]
    shape.stop(0)
    try:
        other = shape.client(1)
        try:
            assert receipts(other, rid) == sorted(MEMORIES)
        finally:
            other.close()
    finally:
        shape.start(0)
