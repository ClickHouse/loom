"""A namespace restored from another's snapshot keeps the memory ids under fresh versions.

The ops addressed by an id alone answer from the one live namespace holding it, a
soft-deleted namespace holds none, and a redaction names its version, which only one
namespace holds. Runs against a server of either storage authority.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._publisher_wait import publisher_wait_s
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any) -> Any:
    org = unique_org("restids")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin", "org_admin"])

    async def _call(op: str, body: dict[str, Any]) -> httpx.Response:
        # Under the Postgres authority a redaction waits out the version's publishers.
        timeout = 60.0 + (publisher_wait_s() if op == "memory.redact" else 0.0)
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=timeout) as c:
            return await c.post(
                f"/v1/{op}",
                json={"org": org, **body},
                headers={"Authorization": f"Bearer {token}"},
            )

    return _call


def _set(ns: str, value: str) -> dict[str, Any]:
    return {
        "namespace": ns,
        "agent": "a",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": value,
        "labels": [],
    }


async def _restored_copy(call: Any, source: str) -> str:
    copy = f"copy-{uuid.uuid4().hex[:8]}"
    snapshot = await call("namespace.snapshot", {"namespace": source})
    assert snapshot.status_code == 200, snapshot.text
    restored = await call(
        "namespace.restore", {"target_namespace": copy, "payload": snapshot.json()}
    )
    assert restored.status_code == 200, restored.text
    return copy


async def test_a_restored_id_follows_the_newest_live_key(call: Any) -> None:
    """A restore can carry a different creation time for the same ID and a new key."""
    ns = f"src-{uuid.uuid4().hex[:8]}"
    value = "The backup runs each Tuesday."
    saved = await call("memory.set", {**_set(ns, value), "wait_for_verdict": True})
    assert saved.status_code == 200, saved.text
    by_id = {"memory_id": saved.json()["memory_id"]}

    async def restore(key: str, created: str) -> None:
        snapshot = await call("namespace.snapshot", {"namespace": ns})
        assert snapshot.status_code == 200, snapshot.text
        payload = snapshot.json()
        (memory,) = payload["memories"]
        memory.update(memory_key=key, created_at=created)
        restored = await call("namespace.restore", {"target_namespace": ns, "payload": payload})
        assert restored.status_code == 200 and restored.json()["restored"], restored.text
        head = await call("memory.get", {"namespace": ns, "agent": "a", "memory_key": key})
        assert head.status_code == 200 and head.json()["memory_id"] == by_id["memory_id"], head.text
        got = await call("memory.get_by_id", by_id)
        assert got.status_code == 200 and got.json()["found"], got.text
        row = got.json()
        assert row["memory_key"] == key and row["value"] == value, got.text
        assert row["created_at"].startswith(created) and row["version"] == head.json()["version"]

    await restore("k", "2025-08-12T09:00:00")
    await restore("schedule", "2025-08-05T09:00:00")
    gone = await call("memory.delete", {"namespace": ns, "agent": "a", "memory_key": "schedule"})
    assert gone.status_code == 200, gone.text
    remaining = await call("memory.get_by_id", by_id)
    assert remaining.json()["found"] and remaining.json()["memory_key"] == "k", remaining.text


@pytest.mark.parametrize("action", ["update", "guarded", "amend", "unpin", "apply_everywhere"])
@pytest.mark.parametrize("axis", ["memory_key", "agent", "user_id", "session_id"])
async def test_a_keyed_write_updates_only_the_requested_copy(
    call: Any, action: str, axis: str
) -> None:
    """A newer copy with the same ID and text must not receive the first key's write."""
    ns = f"src-{uuid.uuid4().hex[:8]}"
    first = {
        "namespace": ns,
        "agent": "a",
        "user_id": "a-reader",
        "session_id": "first",
        "memory_key": "k",
    }
    value = "Run the backup after lunch."
    wanted = {**_set(ns, value), **first, "wait_for_verdict": True}
    if action == "apply_everywhere":
        wanted["tags"] = ["scope:session"]
    saved = await call("memory.pin" if action == "unpin" else "memory.set", wanted)
    assert saved.status_code == 200, saved.text
    snapshot = await call("namespace.snapshot", {"namespace": ns})
    assert snapshot.status_code == 200, snapshot.text
    payload = snapshot.json()
    (memory,) = payload["memories"]
    second = {**first, axis: "second"}
    memory[axis] = second[axis]
    restored = await call("namespace.restore", {"target_namespace": ns, "payload": payload})
    assert restored.status_code == 200 and restored.json()["restored"], restored.text

    async def read(key: dict[str, str]) -> dict[str, Any]:
        got = await call("memory.get", key)
        assert got.status_code == 200 and got.json()["found"], got.text
        return dict(got.json())

    requested, other = await read(first), await read(second)
    assert requested["memory_id"] == other["memory_id"] == saved.json()["memory_id"]
    assert requested["version"] < other["version"]
    assert requested["content_sha256"] == other["content_sha256"]
    fields: dict[str, Any] = {}
    if action in ("update", "guarded"):
        fields["tags"] = ["revised"]
    elif action == "amend":
        fields.update(
            valid_from="2025-08-01T00:00:00Z",
            valid_to="2025-08-03T00:00:00Z",
            value="Run it on Monday.",
        )
    if action in ("guarded", "apply_everywhere"):
        fields["if_match_sha256"] = requested["content_sha256"]
    op = "memory.update" if action == "guarded" else f"memory.{action}"
    result = await call(op, {**first, **fields})
    assert result.status_code == 200, result.text
    done = {"unpin": "unpinned", "apply_everywhere": "applied", "amend": "amended"}.get(
        action, "updated"
    )
    assert result.json()[done], result.text
    assert (await read(second))["version"] == other["version"], result.text
    newer = await read(first)
    assert newer["version"] > requested["version"]
    if action == "unpin":
        assert not newer["pinned"] and (await read(second))["pinned"]
    else:
        assert result.json()["memory_key"] == first["memory_key"]


async def test_a_deleted_copy_leaves_the_source_addressable_by_id(call: Any) -> None:
    source = f"src-{uuid.uuid4().hex[:8]}"
    out = (await call("memory.set", _set(source, "the deploy window is tuesday"))).json()
    copy = await _restored_copy(call, source)
    gone = await call("memory.delete", {"namespace": copy, "agent": "a", "memory_key": "k"})
    assert gone.status_code == 200, gone.text

    got = await call("memory.get_by_id", {"memory_id": out["memory_id"]})
    assert got.json()["found"] is True and got.json()["namespace"] == source, got.text
    updated = await call(
        "memory.update_by_id",
        {"memory_id": out["memory_id"], "value": "the deploy window is wednesday", "labels": []},
    )
    assert updated.json()["updated"] is True, updated.text
    head = await call("memory.get", {"namespace": source, "agent": "a", "memory_key": "k"})
    assert head.json()["value"] == "the deploy window is wednesday", head.text


# A namespace delete reaches the server process that served it at once and every other
# when its copy of the namespace directory lapses (`namespace_kinds._TTL_S`, 30 s).
_DELETE_REACHES_S = 45


async def _answers(
    call: Any, op: str, body: dict[str, Any], field: str, want: bool
) -> dict[str, Any]:
    """`op`'s answer once its `field` is `want`, asked each second until the delete has
    reached the process that serves the call."""
    answer: dict[str, Any] = {}
    for _ in range(_DELETE_REACHES_S):
        answer = (await call(op, body)).json()
        if answer.get(field) is want:
            return answer
        await asyncio.sleep(1.0)
    raise AssertionError(f"{op} never answered {field}={want}: {answer}")


async def test_a_soft_deleted_copy_leaves_the_source_addressable_by_id(call: Any) -> None:
    """Fails when a copy `namespace.delete` soft-deleted still counts as a holder of the
    ids it shares with its source: a caller who reaches both would read and write the
    source's rows by id only once the copy is erased."""
    source = f"src-{uuid.uuid4().hex[:8]}"
    out = (await call("memory.set", _set(source, "the release train leaves on monday"))).json()
    by_id = {"memory_id": out["memory_id"]}
    copy = await _restored_copy(call, source)
    held_twice = await call("memory.get_by_id", by_id)
    assert held_twice.json()["found"] is False, held_twice.text
    deleted = await call("namespace.delete", {"namespace": copy})
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True, deleted.text

    got = await _answers(call, "memory.get_by_id", by_id, "found", True)
    assert got["namespace"] == source, got
    revised = {**by_id, "value": "the release train leaves on tuesday", "labels": []}
    await _answers(call, "memory.update_by_id", revised, "updated", True)
    head = await call("memory.get", {"namespace": source, "agent": "a", "memory_key": "k"})
    assert head.json()["value"] == "the release train leaves on tuesday", head.text
    # A call that names the deleted copy still reads its own row.
    kept = await call("memory.get", {"namespace": copy, "agent": "a", "memory_key": "k"})
    assert kept.json()["value"] == "the release train leaves on monday", kept.text


async def test_a_soft_deleted_namespace_holds_no_id(call: Any) -> None:
    """Fails when a read by id, which names no namespace, lands in a soft-deleted one: the
    copy is the id's one live holder, and after its delete only a call that names it
    reads the row."""
    source = f"src-{uuid.uuid4().hex[:8]}"
    out = (await call("memory.set", _set(source, "the cache is flushed at midnight"))).json()
    by_id = {"memory_id": out["memory_id"]}
    copy = await _restored_copy(call, source)
    gone = await call("memory.delete", {"namespace": source, "agent": "a", "memory_key": "k"})
    assert gone.status_code == 200, gone.text
    got = await call("memory.get_by_id", by_id)
    assert got.json()["found"] is True and got.json()["namespace"] == copy, got.text
    deleted = await call("namespace.delete", {"namespace": copy})
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True, deleted.text

    missing = await _answers(call, "memory.get_by_id", by_id, "found", False)
    assert (missing["namespace"], missing["memory_key"]) == ("", ""), missing
    kept = await call("memory.get", {"namespace": copy, "agent": "a", "memory_key": "k"})
    assert kept.json()["value"] == "the cache is flushed at midnight", kept.text


async def test_two_live_holders_are_not_chosen_between(call: Any) -> None:
    source = f"src-{uuid.uuid4().hex[:8]}"
    out = (await call("memory.set", _set(source, "the build cache lives on disk"))).json()
    await _restored_copy(call, source)
    got = await call("memory.get_by_id", {"memory_id": out["memory_id"]})
    assert got.json()["found"] is False, got.text


async def test_a_redaction_of_the_sources_version_finds_the_source(call: Any) -> None:
    source = f"src-{uuid.uuid4().hex[:8]}"
    first = (await call("memory.set", _set(source, "first text"))).json()
    assert (await call("memory.set", _set(source, "second text"))).status_code == 200
    copy = await _restored_copy(call, source)
    r = await call("memory.redact", {"memory_id": first["memory_id"], "version": first["version"]})
    assert r.json()["redacted"] is True, r.text
    # The copy's versions are its own; its head is untouched.
    head = await call("memory.get", {"namespace": copy, "agent": "a", "memory_key": "k"})
    assert head.json()["value"] == "second text", head.text


async def test_a_replay_is_found_by_its_whole_snapshot_id(call: Any) -> None:
    """A restore is found again by its snapshot id in any spelling of the UUID, and only by
    it: an id that is not a UUID is refused."""
    source = f"src-{uuid.uuid4().hex[:8]}"
    assert (await call("memory.set", _set(source, "a fact"))).status_code == 200
    snapshot = (await call("namespace.snapshot", {"namespace": source})).json()
    target = f"copy-{uuid.uuid4().hex[:8]}"

    async def _restore(snapshot_id: str) -> httpx.Response:
        payload = {**snapshot, "snapshot_id": snapshot_id}
        return await call("namespace.restore", {"target_namespace": target, "payload": payload})

    sid = snapshot["snapshot_id"]
    first = await _restore(sid)
    assert first.status_code == 200 and first.json()["restored"] is True, first.text
    again = await _restore("{" + sid.upper() + "}")
    assert again.status_code == 200 and again.json()["restored"] is False, again.text
    assert again.json()["counts"] == first.json()["counts"]
    assert (await _restore(sid[:8])).status_code == 422
