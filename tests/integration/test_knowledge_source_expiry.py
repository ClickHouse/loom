"""The copy age bound of a source assigned to a worker subject, against ClickHouse and the
server: an expired source loses the copies its sync wrote and nothing else, stays active,
and its worker's next turn imports them again."""

from __future__ import annotations

import contextlib
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import pytest

from tests.integration.test_assigned_source_ch import _aged
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    POLL,
    _assigned,
    _claimed,
    _post,
    _shown,
    _upload,
)


@contextlib.contextmanager
def _pass_over(entry: Any) -> Any:
    """A pass of the retirement worker over `entry`'s org alone: the copy age scan starts
    at the org and reads only its sources, and the queue answers only `entry`. Both are
    shared with every other test's sources and entries."""
    from server.knowledge.app import source_retirements as cleanup
    from server.workers import pass_context

    queued = cleanup.queue.page
    assigned = cleanup.store.assigned_sources_page

    async def own_entry(after: Any) -> list[dict[str, Any]]:
        return [row for row in await queued(after) if row["state_key"] == entry.key]

    async def own_sources(after: Any) -> list[Any]:
        return [row for row in await assigned(after) if row.org == entry.org]

    org_hash = hashlib.sha256(entry.org.encode()).hexdigest().upper()
    with (
        pass_context.ensure_pass(cleanup.WORKER) as ctx,
        mock.patch.object(cleanup.queue, "page", own_entry),
        mock.patch.object(cleanup.store, "assigned_sources_page", own_sources),
    ):
        ctx.resume_cursor = json.dumps([entry.key, json.dumps([org_hash, "", ""])])
        yield


@pytest.mark.asyncio
async def test_an_expired_source_loses_its_copies_and_imports_again(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy of a source not verified within the bound is still found by
    `knowledge.search`, when a document outside the source's key range or a member's own
    document inside it is tombstoned, or when the source's next turn is not a full one."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue
    from server.settings import settings

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "assigned-expiry"
    )
    at = {"org": org, "namespace": HOME}
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")

    # Two copies as a turn uploads them, ended without an error.
    turn = _claimed(control_plane_url, worker, org)
    source_id = turn["source"]["source_id"]
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    copies = []
    for n in (1, 2):
        text = f"Balloon ballast ledger, part {n}. " + "Weigh the sandbags at dawn. " * 6
        put = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**mine, **_upload(f"page-{n}", text)},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        copies.append(put.json()["source_uri"])
    done = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]
    sync = _shown(control_plane_url, member, org)
    assert sync["verified_at"] and sync["copies_expired_at"] == ""

    # A member's own documents: one at an address inside the source's key range, one
    # outside it.
    inside = copies[0].rsplit(":", 1)[0] + ":" + hashlib.sha256(b"members-own").hexdigest()
    outside = "ledgers/ballast.md"
    for uri in (inside, outside):
        body = {"source_uri": uri, "content": "A balloon ballast ledger of my own."}
        added = _post(control_plane_url, writer, "knowledge.add", {**at, **body})
        assert added.status_code == 200, added.text[:300]

    def hits() -> set[str]:
        query = {**at, "query": "balloon ballast ledger", "top_k": 10}
        found = _post(control_plane_url, member, "knowledge.search", query)
        assert found.status_code == 200, found.text[:300]
        return {hit["source_uri"] for hit in found.json()["results"]}

    def held(uri: str) -> bool:
        got = _post(control_plane_url, member, "knowledge.get", {**at, "source_uri": uri})
        assert got.status_code == 200, got.text[:300]
        return bool(got.json()["found"])

    def state() -> dict[str, Any]:
        (row,) = ch_client.query(
            "SELECT state_value, detail FROM loom.code_index_state FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
            parameters={"org": org, "ns": HOME, "key": "knowledge_source:notes"},
        ).result_rows
        return {"state_value": row[0], "detail": json.loads(row[1])}

    def verified(ago: timedelta) -> None:
        """The source's state as left by a worker whose last turn ended `ago`."""
        stored = state()
        at_time = (datetime.now(UTC) - ago).replace(microsecond=0).isoformat()
        detail = {**stored["detail"], "verified_at": at_time, "turn_ended_at": at_time}
        ch_client.insert(
            "loom.code_index_state",
            [[org, HOME, "knowledge_source:notes", stored["state_value"], json.dumps(detail)]],
            column_names=["org", "namespace", "state_key", "state_value", "detail"],
        )

    entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME, queue.EXPIRED)
    bound = timedelta(seconds=int(settings.knowledge_source_worker_copy_max_age_seconds))
    ch = get_client()
    try:
        await ch.connect()
        # Inside the bound a pass queues nothing and every copy is served.
        verified(bound - timedelta(hours=1))
        with _pass_over(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        assert set(copies) <= hits() and all(held(uri) for uri in copies)
        assert state()["detail"]["last_full_at"]

        # Past it the pass queues the entry and retires the copies the sync wrote.
        verified(bound + timedelta(hours=1))
        with _pass_over(entry):
            await cleanup.run_once()
        assert await queue.pending(entry)
        assert not set(copies) & hits() and not any(held(uri) for uri in copies)
        assert {inside, outside} <= hits() and held(inside) and held(outside)
        live = ch_client.query(
            "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND superseded_at IS NULL ORDER BY source_uri",
            parameters={"org": org, "ns": HOME},
        ).result_rows
        assert [row[0] for row in live] == sorted([inside, outside])

        # The source stays registered and says when its copies went; no turn starts
        # while the entry waits for an upload still in flight.
        sync = _shown(control_plane_url, member, org)
        assert sync["copies_expired_at"] and sync["status"] == "ok"
        assert state()["detail"]["last_full_at"] == ""
        claim = {"org": org, **POLL}
        waits = _post(control_plane_url, worker, "knowledge.source.worker.claim", claim)
        assert waits.status_code == 200 and waits.json()["status"] == "none", waits.text[:300]

        # Past the entry's age the worker clears it; the next turn lists everything and
        # counts no copy against the cap, and what it uploads is found again.
        await queue.write(_aged(entry), pending=True)
        with _pass_over(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        again = _claimed(control_plane_url, worker, org)
        assert (again["source"]["full"], again["source"]["remaining_documents"]) == (True, 2000)
        text = "Balloon ballast ledger, part 1. " + "Weigh the sandbags at dawn. " * 6
        put = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**at, "name": "notes", "claim": again["claim"], **_upload("page-1", text)},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        assert put.json()["source_uri"] == copies[0] and copies[0] in hits()
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()
