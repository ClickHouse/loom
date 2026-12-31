"""End-to-end check for the two-mode memory capture split.

memory.set is the autonomous-mode path (Claude-judged; default `pinned=False`).
memory.pin is the explicit-mode path (user-driven; forces `pinned=True`).
Both write to `loom.memory`; only the `pinned` column differs. The
dashboard renders a PINNED badge on the explicit ones. A pin of a row read with
memory.get, sending back what the read served and its hash, keeps the row's fields,
and is refused when the value changed since the read.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest

from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# No flaky-rerun marker: every read-after-write below goes through `_list_until` or
# `_get_until`, which poll memory.list / memory.get until the freshly-written row is
# visible (RMT FINAL view of a new insert can lag a beat).


def _mint(namespace: str) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject="test-memory-pin",
        org="test-org",
        namespaces=[namespace],
        roles=["writer"],
        ttl_seconds=600,
        is_service_account=True,
    )


def _send(base_url: str, path: str, token: str, body: dict) -> httpx.Response:
    return httpx.post(
        f"{base_url}{path}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=10.0,
    )


def _post(base_url: str, path: str, token: str, body: dict) -> dict:
    r = _send(base_url, path, token, body)
    assert r.status_code == 200, f"{path} {r.status_code}: {r.text}"
    return r.json()


async def _list_until(
    base_url: str, token: str, identity: dict, expect_key: str, timeout_s: float = 15.0
) -> dict:
    """memory.list with retry — CH Cloud's FINAL view of fresh inserts can lag a beat."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    last = None
    while asyncio.get_event_loop().time() < deadline:
        last = _post(base_url, "/v1/memory.list", token, identity)
        if any(e["memory_key"] == expect_key for e in last["entries"]):
            return last
        await asyncio.sleep(0.2)
    return last  # let caller assert / fail meaningfully


@pytest.mark.asyncio
async def test_memory_set_defaults_pinned_false() -> None:
    """memory.set via HTTP writes a row with pinned=False."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    ns = f"pintest-{os.urandom(4).hex()}"
    tok = _mint(ns)
    identity = {"org": "test-org", "namespace": ns, "agent": "test-agent"}

    body = {
        **identity,
        "memory_key": "auto_probe",
        "memory_type": "semantic",
        "value": "autonomous",
    }
    out = _post(base, "/v1/memory.set", tok, body)
    assert out.get("pinned") is False, out

    listing = await _list_until(base, tok, identity, expect_key="auto_probe")
    row = next((e for e in listing["entries"] if e["memory_key"] == "auto_probe"), None)
    assert row is not None, listing
    assert row["pinned"] is False, row


@pytest.mark.asyncio
async def test_memory_pin_writes_pinned_true() -> None:
    """memory.pin forces pinned=True regardless of input."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    ns = f"pintest-{os.urandom(4).hex()}"
    tok = _mint(ns)
    identity = {"org": "test-org", "namespace": ns, "agent": "test-agent"}

    body = {
        **identity,
        "memory_key": "pin_probe",
        "memory_type": "semantic",
        "value": "explicit",
        "labels": [],
    }
    out = _post(base, "/v1/memory.pin", tok, body)
    assert out.get("pinned") is True, out

    listing = await _list_until(base, tok, identity, expect_key="pin_probe")
    row = next((e for e in listing["entries"] if e["memory_key"] == "pin_probe"), None)
    assert row is not None, listing
    assert row["pinned"] is True, row


@pytest.mark.asyncio
async def test_both_modes_coexist_in_one_list() -> None:
    """One namespace holds both autonomous and pinned rows, distinguishable in list."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    ns = f"pintest-{os.urandom(4).hex()}"
    tok = _mint(ns)
    identity = {"org": "test-org", "namespace": ns, "agent": "test-agent"}

    _post(
        base,
        "/v1/memory.set",
        tok,
        {
            **identity,
            "memory_key": "coexist_auto",
            "memory_type": "semantic",
            "value": "autonomous",
        },
    )
    _post(
        base,
        "/v1/memory.pin",
        tok,
        {
            **identity,
            "memory_key": "coexist_pin",
            "memory_type": "semantic",
            "value": "pinned",
        },
    )

    # Poll for BOTH keys: async_insert can surface them out of order, so waiting
    # only for coexist_pin could observe a listing where coexist_auto isn't in yet.
    await _list_until(base, tok, identity, expect_key="coexist_auto")
    listing = await _list_until(base, tok, identity, expect_key="coexist_pin")
    by_key = {e["memory_key"]: e["pinned"] for e in listing["entries"]}
    assert by_key.get("coexist_auto") is False, by_key
    assert by_key.get("coexist_pin") is True, by_key


# The fields the dashboard's pin sends back from the row it read (frontend/src/api/memory.ts
# pinMemory): memory.pin writes a whole new version, so a field left out is lost.
_PIN_ECHOED = (
    "value",
    "memory_type",
    "tags",
    "entities",
    "confidence",
    "sensitivity",
    "source_trace",
    "source_resource_id",
    "valid_at",
    "valid_to",
    "char_limit",
)


async def _get_until(base_url: str, token: str, body: dict, *, pinned: bool, sha: str = "") -> dict:
    """memory.get with retry until the row is found with the given pin state (and,
    when `sha` is given, that value): a lagging replica can serve the previous version."""
    deadline = asyncio.get_event_loop().time() + 15.0
    got: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        got = _post(base_url, "/v1/memory.get", token, body)
        if (
            got.get("found")
            and got.get("pinned") is pinned
            and (not sha or got.get("content_sha256") == sha)
        ):
            return got
        await asyncio.sleep(0.2)
    return got


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_pin_change_on_update_writes_no_version(mint_test_token, pinned: bool) -> None:
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set")
    org, ns = unique_org("memory-pin"), "pins"
    tok = mint_test_token(org=org, namespaces=[ns])
    key = {"org": org, "namespace": ns, "agent": "test-agent", "memory_key": "freeze"}
    op = "memory.pin" if pinned else "memory.set"
    _post(base, f"/v1/{op}", tok, {**key, "value": "Deploys freeze on Friday.", "labels": []})
    before = await _get_until(base, tok, key, pinned=pinned)
    assert before["found"]
    for name, address in (
        ("memory.update", key),
        ("memory.update_by_id", {"org": org, "memory_id": before["memory_id"]}),
    ):
        r = _send(base, f"/v1/{name}", tok, {**address, "pinned": not pinned, "value": "New rule"})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["ignored_args"] == ["pinned"]
        after = _post(base, "/v1/memory.get", tok, key)
        assert after["pinned"] is pinned
        assert after["version"] == before["version"] and after["value"] == before["value"]


@pytest.mark.asyncio
async def test_pin_of_a_read_row_keeps_its_fields(mint_test_token) -> None:
    """A pin that sends back what memory.get served keeps every carried field."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    org, ns = unique_org("memory-pin"), "pins"
    tok = mint_test_token(org=org, namespaces=[ns])
    key = {"org": org, "namespace": ns, "agent": "test-agent", "memory_key": "freeze"}

    _post(
        base,
        "/v1/memory.set",
        tok,
        {
            **key,
            "memory_type": "preference",
            "value": "deploys freeze on Fridays",
            "tags": ["infra", "prod"],
            "entities": ["deploy"],
            "confidence": 0.8,
            "sensitivity": "medium",
            "source_trace": "conversation:t1",
            "source_resource_id": "doc-1",
            "valid_at": "2026-01-01T00:00:00Z",
            "valid_to": "2099-01-01T00:00:00Z",
            "char_limit": 200,
        },
    )
    before = await _get_until(base, tok, key, pinned=False)
    assert before.get("found"), before
    # The write stored every field, so the comparison after the pin is not of defaults.
    assert before["value"] == "deploys freeze on Fridays", before
    assert before["memory_type"] == "preference", before
    assert {"infra", "prod"} <= set(before["tags"]), before
    assert before["entities"] == ["deploy"], before
    assert before["confidence"] == pytest.approx(0.8, abs=1e-6), before
    assert before["sensitivity"] == "medium", before
    assert before["source_trace"] == "conversation:t1", before
    assert before["source_resource_id"] == "doc-1", before
    assert str(before["valid_at"]).startswith("2026-01-01T00:00:00"), before
    assert str(before["valid_to"]).startswith("2099-01-01T00:00:00"), before
    assert before["char_limit"] == 200, before

    pin = {
        **key,
        **{f: before[f] for f in _PIN_ECHOED},
        "if_match_sha256": before["content_sha256"],
    }
    out = _post(base, "/v1/memory.pin", tok, pin)
    assert out.get("pinned") is True, out

    after = await _get_until(base, tok, key, pinned=True)
    assert after.get("pinned") is True, after
    assert {f: after[f] for f in _PIN_ECHOED} == {f: before[f] for f in _PIN_ECHOED}
    assert after["source_class"] == before["source_class"] == "extracted", after


@pytest.mark.asyncio
async def test_pin_of_a_stale_read_is_refused(mint_test_token) -> None:
    """A pin carrying the hash of a value that has since changed answers 409, so the
    change is not reverted to what was read."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    org, ns = unique_org("memory-pin"), "pins"
    tok = mint_test_token(org=org, namespaces=[ns])
    key = {"org": org, "namespace": ns, "agent": "test-agent", "memory_key": "freeze"}

    _post(base, "/v1/memory.set", tok, {**key, "value": "deploys freeze on Fridays"})
    before = await _get_until(base, tok, key, pinned=False)
    assert before.get("found"), before
    changed = _post(base, "/v1/memory.set", tok, {**key, "value": "deploys freeze on Thursdays"})

    r = _send(
        base,
        "/v1/memory.pin",
        tok,
        {**key, "value": before["value"], "if_match_sha256": before["content_sha256"]},
    )
    assert r.status_code == 409, r.text
    assert "PRECONDITION_FAILED" in r.text, r.text
    now = await _get_until(base, tok, key, pinned=False, sha=changed["content_sha256"])
    assert now["value"] == "deploys freeze on Thursdays" and now["pinned"] is False, now


_PINNED = "release branches are cut on Tuesdays"
_OTHER = "release branches are cut on Fridays"
# What tells an agent how to get round a pin; no refusal names one.
_BYPASSES = ("memory.update", "memory.unpin", "pinned=true", "unpin", "own key")


def _refused(r: httpx.Response, key: str, blocker: str) -> None:
    """`r` is the refusal for the pinned row `blocker` of `key`, and teaches no way round it."""
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "PINNED_CONFLICT", detail
    assert (detail["pinned_blocker_id"], detail["peer_ids"]) == (blocker, [blocker]), detail
    assert detail["message"].startswith(f"`{key}` is pinned and was not changed."), detail
    assert not [b for b in _BYPASSES if b in detail["message"]], detail


@pytest.mark.asyncio
async def test_another_agents_write_to_a_pinned_key_is_refused(mint_test_token) -> None:
    """A pinned key keeps its value whichever agent or session writes it, point or batch."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    org, ns = unique_org("memory-pin"), "pins"
    tok = mint_test_token(org=org, namespaces=[ns])
    key = {"org": org, "namespace": ns, "memory_key": "release-cut"}
    pin = _post(
        base, "/v1/memory.pin", tok, {**key, "agent": "first", "value": _PINNED, "labels": []}
    )

    for writer in ({"agent": "second"}, {"agent": "first", "session_id": "s-2"}):
        write = {**key, **writer, "value": _OTHER}
        _refused(_send(base, "/v1/memory.set", tok, write), key["memory_key"], pin["memory_id"])
        dry = _post(base, "/v1/memory.set", tok, {**write, "dry_run": True})
        assert (dry["conflict_verdict"], dry["noop"]) == ("rejected", True), dry
        assert "is pinned and was not changed" in dry["next"], dry
        # The writer holds no row of its own, so its read falls back to the pinned one.
        assert _post(base, "/v1/memory.get", tok, {**key, **writer})["value"] == _PINNED

    batch = _post(
        base,
        "/v1/memory.bulk_set",
        tok,
        {
            "org": org,
            "namespace": ns,
            "agent": "second",
            "entries": [
                {"memory_key": key["memory_key"], "value": _OTHER},
                {"memory_key": "review-day", "value": "reviews close on Mondays"},
            ],
        },
    )
    assert batch["skipped_pinned"] == [key["memory_key"]], batch
    refused, written = batch["written"]
    assert (refused["version"], refused["conflict_verdict"]) == (0, "pinned"), batch
    assert refused["pinned_blocker_id"] == pin["memory_id"], batch
    assert written["version"] > 0, batch

    # The pinned text again contradicts nothing, a write of another scope stands beside the
    # rule, and a write that pins is the user's own word.
    for write in (
        {"value": _OTHER, "tags": ["scope:session"], "session_id": "s-3"},
        {"value": _PINNED},
        {"value": _OTHER, "pinned": True},
    ):
        out = _post(base, "/v1/memory.set", tok, {**key, "agent": "second", **write})
        assert out["version"] > 0, out


@pytest.mark.asyncio
async def test_update_copy_and_restore_beside_a_pin_are_refused(mint_test_token) -> None:
    """The other doors to a pinned key: a revision of another agent's own row, the undo of
    its retirement and a copy from another namespace."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    org, ns, source_ns = unique_org("memory-pin"), "pins", "pin-sources"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    key = {"org": org, "namespace": ns, "memory_key": "release-cut"}
    second = {**key, "agent": "second"}
    _post(
        base,
        "/v1/namespace.register",
        tok,
        {
            "org": org,
            "namespace": ns,
            "owner_email": "",
            "default_conflict_policy": "newest_wins",
        },
    )

    _post(base, "/v1/memory.set", tok, {**second, "value": _OTHER, "labels": []})
    pin = _post(
        base, "/v1/memory.pin", tok, {**key, "agent": "first", "value": _PINNED, "labels": []}
    )
    blocker = (key["memory_key"], pin["memory_id"])
    # The pin retired the older row of its key; an undo would serve that text beside the pin.
    _refused(_send(base, "/v1/memory.restore", tok, second), *blocker)

    # A row that repeats the pinned text may stand beside it, and take tags, but no new text.
    _post(base, "/v1/memory.set", tok, {**second, "value": _PINNED, "labels": []})
    tagged = _post(base, "/v1/memory.update", tok, {**second, "tags": ["infra"]})
    assert tagged["updated"] is True, tagged
    _refused(
        _send(base, "/v1/memory.update", tok, {**second, "value": _OTHER, "labels": []}), *blocker
    )

    source = {**key, "namespace": source_ns, "agent": "second"}
    # The source is an independent fixture. A write derived from the pin reads
    # above would be refused before the copy reaches the destination pin.
    writer = mint_test_token(org=org, namespaces=[source_ns], subject="source-writer")
    src = _post(base, "/v1/memory.set", writer, {**source, "value": _OTHER, "labels": []})
    copy = {"from_org": org, "from_namespace": source_ns, "to_namespace": ns}
    by_key = {**copy, "memory_key": key["memory_key"]}
    by_id = {**copy, "from_memory_id": src["memory_id"]}
    _refused(_send(base, "/v1/memory.copy_to", tok, by_key), *blocker)
    _refused(_send(base, "/v1/memory.cross_promote", tok, by_id), *blocker)
    # Under a key nothing pins, the same copy lands.
    assert _post(base, "/v1/memory.copy_to", tok, {**by_key, "target_key": "cut"})["copied"]


@pytest.mark.asyncio
async def test_another_users_pin_is_neither_a_block_nor_named(mint_test_token) -> None:
    """A user's own pinned row guards that user's key: another user's write of the key, and a
    shared one, lands, and its answer says nothing of the pin."""
    base = os.environ.get("LOOM_BASE_URL")
    if not base:
        pytest.skip("LOOM_BASE_URL not set — start the control plane first")
    org, ns = unique_org("memory-pin"), "pins"
    tok = mint_test_token(org=org, namespaces=[ns])
    key = {"org": org, "namespace": ns, "agent": "first", "memory_key": "editor"}
    pin = _post(
        base,
        "/v1/memory.pin",
        tok,
        {**key, "user_id": "alice", "value": "alice uses vim", "labels": []},
    )

    for user in ("bob", "-"):
        write = {**key, "user_id": user, "value": "bob prefers emacs with evil mode"}
        r = _send(base, "/v1/memory.set", tok, write)
        assert r.status_code == 200 and r.json()["version"] > 0, r.text
        assert pin["memory_id"] not in r.text and "vim" not in r.text, r.text
