"""loom.capture_inbox against a live server under the ClickHouse authority: a capture in a
session answers `queued` and its row lands in loom.memory after the answer, the same row a
capture written before its answer stores, leaving no entry; an entry a stopped process left
lands by the sweep, whose page leaves out a held org's entries; observe.crystallize lands
its session's entries before it reads them; a user erasure deletes the user's entries, and
an entry accepted before the erasure was requested that it did not find is refused when it
lands; an entry a blacklist pattern added while it waited matches is dropped.

The entries a stopped process leaves are made in this process by the real handler with its
landing switched off (`_left`). The server's own sweep lands an entry once it is
`capture_sweep_grace_seconds` (30 s) old, so a test that sweeps here makes its entries a
few seconds old and sweeps with a shorter grace, or asserts only what either sweep does."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.memory.api.models_observe import ObserveRecordInput
from server.memory.app import capture_landing
from server.memory.app.observe import handle_observe_record
from server.memory.store import capture_inbox
from server.memory.store.capture_inbox import Entry
from server.memory.workers import capture_sweep
from server.settings import settings
from tests.integration._eventually import eventually, wait_until
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        pg.enabled(), reason="under the Postgres authority a capture is written before its answer"
    ),
]

NS = "captured"
# Columns two writes of one call hold apart: who and which session, the key and id, and the
# times each write took.
_APART = {"user_id", "session_id", "memory_key", "memory_id", "version"}


@pytest.fixture
async def connected() -> AsyncIterator[None]:
    """This process's ClickHouse client, which the handler and the sweep run here use."""
    ch = get_client()
    await ch.connect()
    try:
        yield
    finally:
        await ch.disconnect()


def _call(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{base}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _tool_call(org: str, user_id: str, session_id: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "agent": "coder",
        "user_id": user_id,
        "session_id": session_id,
        "tool_name": "Bash",
        "tool_input": {"command": "ls docs"},
        "tool_output": {"stdout": "index.md\nsetup.md", "stderr": ""},
    }


def _row(ch_client: Any, org: str, key: str) -> dict[str, Any] | None:
    rows = list(
        ch_client.query(
            "SELECT * FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
            "AND memory_key = {key:String}",
            parameters={"org": org, "ns": NS, "key": key},
        ).named_results()
    )
    return rows[0] if rows else None


def _entries(ch_client: Any, org: str) -> list[str]:
    return [
        str(r["entry"])
        for r in ch_client.query(
            "SELECT entry FROM loom.capture_inbox WHERE org = {org:String}",
            parameters={"org": org},
        ).named_results()
    ]


async def _landed(ch_client: Any, org: str, key: str) -> dict[str, Any]:
    async def found() -> dict[str, Any] | None:
        return _row(ch_client, org, key)

    return await eventually(found, max_wait=30, description=f"{key} in loom.memory")


async def _left(
    monkeypatch: pytest.MonkeyPatch, org: str, user_id: str, session_id: str, *, age_s: float = 0
) -> Entry:
    """The entry of a capture whose process stopped before landing it, accepted `age_s`
    seconds ago."""
    kept: list[Entry] = []
    with monkeypatch.context() as m:
        m.setattr(capture_landing, "schedule", kept.append)
        accepted = naive_utc_now() - timedelta(seconds=age_s)
        m.setattr(capture_inbox, "naive_utc_now", lambda: accepted)
        call = _tool_call(org, user_id, session_id)
        call["tool_input"] = {"command": f"cat notes-{uuid.uuid4().hex[:8]}.md"}
        out = await handle_observe_record(ObserveRecordInput(**call))
    assert out.queued
    (entry,) = kept
    assert entry.row["memory_key"] == out.memory_key
    return entry


async def test_a_capture_answers_queued_and_lands_the_row_a_written_capture_stores(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org = unique_org("capture-inbox")
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    queued = _call(control_plane_url, token, "observe.record", _tool_call(org, "u-1", "s-1"))
    # The namespace's shared scope is written before the answer.
    written = _call(control_plane_url, token, "observe.record", _tool_call(org, "-", "-"))
    assert (queued["queued"], written["queued"]) == (True, False)
    assert queued["content_sha256"] == written["content_sha256"]

    row = await _landed(ch_client, org, queued["memory_key"])
    twin = _row(ch_client, org, written["memory_key"])
    assert twin is not None
    assert (row["user_id"], row["session_id"], twin["user_id"], twin["session_id"]) == (
        "u-1",
        "s-1",
        "-",
        "-",
    )
    differ = {
        column
        for column, value in row.items()
        if column not in _APART and not isinstance(value, datetime) and value != twin[column]
    }
    assert not differ, {c: (row[c], twin[c]) for c in differ}
    assert row["actor"] and row["source_class"]
    assert json.loads(row["value"])["tool_name"] == "Bash"

    got = _call(
        control_plane_url,
        token,
        "memory.get",
        {
            "org": org,
            "namespace": NS,
            "agent": "coder",
            "user_id": "u-1",
            "session_id": "s-1",
            "memory_key": queued["memory_key"],
        },
    )
    assert got["content_sha256"] == queued["content_sha256"]

    async def gone() -> bool:
        return not _entries(ch_client, org)

    await eventually(gone, max_wait=30, description="the landed entry deleted")


async def test_the_sweep_lands_an_entry_a_stopped_process_left(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, connected: None
) -> None:
    org = unique_org("capture-sweep")
    monkeypatch.setattr(settings, "capture_sweep_grace_seconds", 1.0)
    entry = await _left(monkeypatch, org, "u-1", "s-1", age_s=5)
    assert _entries(ch_client, org) == [entry.key]

    counts = await capture_sweep.run_pass()
    assert counts["landed"] >= 1, counts
    row = _row(ch_client, org, entry.row["memory_key"])
    assert row is not None
    assert row["content_sha256"].decode() == entry.row["content_sha256"]
    assert _entries(ch_client, org) == []


async def test_the_sweeps_page_leaves_out_the_orgs_it_holds(
    monkeypatch: pytest.MonkeyPatch, connected: None
) -> None:
    """A held org's entries stay the oldest until it takes work again: the page leaves them
    out, so they never fill it."""
    held = await _left(monkeypatch, unique_org("capture-held"), "u-1", "s-1", age_s=10)
    kept = await _left(monkeypatch, unique_org("capture-kept"), "u-1", "s-1", age_s=5)
    aged = await capture_inbox.aged(naive_utc_now(), limit=400, per_org=1, skip=[held.org])
    page = [e.key for e in aged]
    assert kept.key in page and held.key not in page
    await capture_inbox.delete([held.key, kept.key])


async def test_crystallize_lands_its_sessions_entries_before_it_reads_them(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    connected: None,
) -> None:
    org = unique_org("capture-crystallize")
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    entry = await _left(monkeypatch, org, "u-1", "s-2")
    done = _call(
        control_plane_url,
        token,
        "observe.crystallize",
        {"org": org, "namespace": NS, "agent": "coder", "user_id": "u-1", "session_id": "s-2"},
    )
    assert done["enqueued"] == 1, done
    assert _row(ch_client, org, entry.row["memory_key"]) is not None
    assert _entries(ch_client, org) == []


async def test_a_user_erasure_deletes_the_users_entries_and_refuses_one_it_missed(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    connected: None,
) -> None:
    org = unique_org("capture-erasure")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    erased = await _left(monkeypatch, org, "u-gone", "s-1")
    kept = await _left(monkeypatch, org, "u-kept", "s-1")

    requested = _call(
        control_plane_url,
        admin,
        "erasure.request",
        {
            "org": org,
            "scope_type": "user_id",
            "scope_value": "u-gone",
            "requester": "ops@loom.test",
        },
    )
    wait_until(
        lambda: (
            _call(
                control_plane_url,
                admin,
                "erasure.status",
                {"org": org, "erasure_id": requested["erasure_id"]},
            )["status"]
            == "completed"
        ),
        max_wait=120,
        description="the erasure to complete",
    )
    left = _entries(ch_client, org)
    assert erased.key not in left
    # The server's sweep may have landed the other user's entry while the erasure ran.
    assert kept.key in left or _row(ch_client, org, kept.row["memory_key"]) is not None

    # An entry the erasure's step did not find, accepted before it was requested: refused by
    # this pass or by the server's.
    missed = await _left(monkeypatch, org, "u-gone", "s-1", age_s=600)
    await capture_sweep.run_pass()
    assert _row(ch_client, org, missed.row["memory_key"]) is None
    assert _row(ch_client, org, erased.row["memory_key"]) is None
    assert missed.key not in _entries(ch_client, org)


async def test_a_pattern_added_while_a_capture_waited_drops_it(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    connected: None,
) -> None:
    org = unique_org("capture-blacklist")
    token = mint_test_token(org=org, namespaces=[NS], roles=["admin"])
    entry = await _left(monkeypatch, org, "u-1", "s-3")
    value = json.loads(entry.row["value"])
    found = re.search(r"notes-[0-9a-f]{8}", value["narrative"])
    assert found is not None, value
    _call(
        control_plane_url,
        token,
        "blacklist.add",
        {"org": org, "namespace": NS, "pattern": found.group(0), "reason": "a secret"},
    )
    done = _call(
        control_plane_url,
        token,
        "observe.crystallize",
        {"org": org, "namespace": NS, "agent": "coder", "user_id": "u-1", "session_id": "s-3"},
    )
    # Nothing of the session landed: crystallize has nothing to read.
    assert done["enqueued"] == 0, done
    assert _entries(ch_client, org) == []
    assert _row(ch_client, org, entry.row["memory_key"]) is None
