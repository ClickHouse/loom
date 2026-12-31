"""The absent-share guard per partition, against a real ClickHouse and a running server: a
worker source whose copies were put in three partitions, whose full listing loses one
partition whole and a few copies of another, keeps the lost partition's copies, retires
the few, names the held partition to a reader of the namespace and to an org admin's
`ops.incidents`, and retires it in the turn after the subject that assigned the source
accepts the loss."""

from __future__ import annotations

import functools
from typing import Any

import httpx

from tests.integration._resources import past_rate_limit_sync
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    HOST,
    _assigned,
    _claimed,
    _post,
    _shown,
    _upload,
)

COMMIT = "knowledge.source.worker.commit"
# The copies of each partition the source holds before the listing loses any.
SIZES = {"eu-west": 60, "us-east": 40, "ap-south": 25}
# A commit carries at most this many observations.
PAGE = 40


def _ids(partition: str) -> list[str]:
    return [f"{partition}-{n:03d}" for n in range(SIZES[partition])]


def _turn(base: str, worker: str, org: str) -> dict[str, Any]:
    """The scope of a claimed full turn's ops: the org, the source and the claim."""
    turn = _claimed(base, worker, org)
    assert "partitions" in turn["server_features"] and turn["source"]["full"] is True, turn
    return {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}


def _commit(base: str, worker: str, body: dict[str, Any]) -> httpx.Response:
    """The answer to one commit, sent again while a rate limit refuses it."""
    return past_rate_limit_sync(functools.partial(_post, base, worker, COMMIT, body))


def _report(base: str, worker: str, at: dict[str, Any], absent: list[str]) -> list[Any]:
    """The answers to a full turn's commits whose complete listing lacks `absent`, each
    commit declaring the whole number and its count by partition, then its last one."""
    by_partition: dict[str, int] = {}
    for one in absent:
        partition = one.rsplit("-", 1)[0]
        by_partition[partition] = by_partition.get(partition, 0) + 1
    listed = sum(SIZES.values()) - len(absent)
    counts = {"listed": listed, "absent": len(absent), "absent_by_partition": by_partition}
    answers = []
    seq = 1
    for start in range(0, len(absent), PAGE):
        seen = [{"document_id": one, "kind": "absent"} for one in absent[start : start + PAGE]]
        body = {**at, "seq": seq, "listing": "complete", "counts": counts, "observations": seen}
        answer = _commit(base, worker, body)
        assert answer.status_code == 200, answer.text[:300]
        answers.append(answer.json())
        seq += 1
    last = {**at, "seq": seq, "done": True, "listing": "complete", "counts": counts}
    ended = _commit(base, worker, {**last, "absence_checked": True})
    assert ended.status_code == 200, ended.text[:300]
    return [*answers, ended.json()]


def _stored(base: str, worker: str, at: dict[str, Any]) -> list[str]:
    """The ids of the source's live copies, as its worker reads them."""
    found: list[str] = []
    after = ""
    while True:
        page = _post(base, worker, "knowledge.source.worker.stored", {**at, "after": after})
        assert page.status_code == 200, page.text[:300]
        found += [item["document_id"] for item in page.json()["items"]]
        after = page.json()["next"]
        if not after:
            return sorted(found)


def test_a_vanished_partition_is_held_while_the_others_retire(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a partition the listing lost whole is retired, holds the loss of
    another partition with it, is not named in `sync.held_partitions` and
    `ops.incidents`, fails its source, or survives the turn after an acceptance."""
    base = control_plane_url
    org, worker = _assigned(
        base,
        mint_test_token,
        ch_client,
        worker_source_org,
        "worker-partitions",
        selection="listed",
        items=[{"id": "space-1"}],
    )
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    admin = mint_test_token(org=org, roles=["org_admin"], subject="olga")
    source = {"org": org, "namespace": HOME, "name": "notes"}
    at = _turn(base, worker, org)
    for partition in SIZES:
        for one in _ids(partition):
            body = {**at, **_upload(one, f"The {partition} record {one}."), "partition": partition}
            send = functools.partial(_post, base, worker, "knowledge.source.worker.put", body)
            put = past_rate_limit_sync(send)
            assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    done = {**at, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 125}}
    assert _commit(base, worker, {**done, "absence_checked": True}).status_code == 200

    # The listing loses the region `ap-south` whole and three copies of `eu-west`.
    lost, few = _ids("ap-south"), _ids("eu-west")[:3]
    asked = _post(base, writer, "knowledge.source.sync_now", {**source, "full": True})
    assert asked.status_code == 200, asked.text[:300]
    at = _turn(base, worker, org)
    answers = _report(base, worker, at, few + lost)
    held = [("ap-south", 25, 25)]
    assert sum(answer["retired"] for answer in answers) == 3
    last = answers[-1]
    assert last["absent_held"] == 25
    assert [(p["partition"], p["absent"], p["copies"]) for p in last["held_partitions"]] == held

    sync = _shown(base, viewer, org)
    assert (sync["status"], sync["absent_held"]) == ("ok", 25)
    assert [(p["partition"], p["absent"], p["copies"]) for p in sync["held_partitions"]] == held
    incidents = _post(base, admin, "ops.incidents", {"org": org})
    assert incidents.status_code == 200, incidents.text[:300]
    sources = incidents.json()["sources"]
    assert sources["partitions_held"] == 1
    assert sources["partitions_held_sample"] == [
        {"namespace": HOME, "name": "notes", "partition": "ap-south", "absent": 25, "copies": 25}
    ]

    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    accepted = _post(base, host, "knowledge.source.sync_now", {**source, "accept_absent": True})
    assert accepted.status_code == 200, accepted.text[:300]
    # A turn's last commit gives its claim back, so the next turn reads what this one left.
    at = _turn(base, worker, org)
    left = _stored(base, worker, at)
    assert set(lost) <= set(left) and set(left).isdisjoint(few)
    answers = _report(base, worker, at, lost)
    assert sum(answer["retired"] for answer in answers) == 25
    assert (answers[-1]["absent_held"], answers[-1]["held_partitions"]) == (0, [])
    sync = _shown(base, viewer, org)
    assert (sync["status"], sync["absent_held"], sync["held_partitions"]) == ("ok", 0, [])
    asked = _post(base, writer, "knowledge.source.sync_now", {**source, "full": True})
    assert asked.status_code == 200, asked.text[:300]
    assert set(_stored(base, worker, _turn(base, worker, org))).isdisjoint(lost)
