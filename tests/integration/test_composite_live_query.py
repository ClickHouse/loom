"""A composite read run through `live.query` on the test's own ClickHouse, through the
real HTTP router in this process: a reader of the namespace runs the approved version, each
part answering its own status, coverage and receipt; a part whose input found nothing is
narrowed away and leaves the call complete; a newer pending version leaves the approved one
running; the ledger row names each part; and a reader of another namespace, and a call of
a name nobody approved, get the entry of an operation that does not exist."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from tests.fixtures.composite_decl import composite_decl
from tests.integration._catalog import served as served  # the fixture
from tests.integration._live_targets import post, token
from tests.integration._resources import unique_org

NAME = "blocker_fixes"


async def _approved(served: Any, mint: Any, org: str, ns: str, **changes: Any) -> str:
    """The digest of `blocker_fixes` set in `ns` by its admin and approved by a person."""
    admin = token(mint, org, ns, "admin")
    declaration = {**composite_decl(), "org": org, "namespace": ns, **changes}
    stored = await post(served, admin, "knowledge.composite.set", declaration)
    assert stored.status_code == 200, stored.text[:500]
    digest = stored.json()["digest"]
    person = mint(
        org=org,
        namespaces=[ns],
        roles=["admin"],
        subject=f"ada-{ns}@example.com",
        is_service_account=False,
    )
    approve = {"org": org, "namespace": ns, "name": NAME, "digest": digest}
    approved = await post(served, person, "knowledge.composite.approve", approve)
    assert approved.status_code == 200, approved.text[:500]
    return str(digest)


async def _run(served: Any, bearer: str, org: str, ns: str, op: str) -> tuple[dict[str, Any], str]:
    """The one call entry `live.query` answers for `op`, and the request's id."""
    body = {"org": org, "namespace": ns, "calls": [{"op": op, "params": {"topic": "crash"}}]}
    r = await post(served, bearer, "live.query", body)
    assert r.status_code == 200, r.text[:500]
    [entry] = r.json()["calls"]
    return entry, r.headers["x-request-id"]


async def _ledger_parts(org: str, request_id: str) -> str:
    """The `out_composite_parts` of the request's ledger row, once it has landed."""
    from server.core.ch import get_client
    from server.observability import events

    sql = (
        "SELECT args['out_composite_parts'] AS parts FROM loom.agent_events"
        " WHERE org = {org:String} AND operation = 'live.query'"
        " AND request_id = {rid:String}"
    )
    deadline = time.monotonic() + 30
    while True:
        await events.get_emitter().flush_now()
        rows = await get_client().query_all(sql, params={"org": org, "rid": request_id})
        if rows or time.monotonic() > deadline:
            return str(rows[0]["parts"]) if rows else ""
        await asyncio.sleep(0.5)


async def test_a_reader_runs_the_approved_composite_through_live_query(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("comp-run"), f"comp-{uuid.uuid4().hex[:6]}"
    digest = await _approved(served, mint_test_token, org, ns)
    viewer = token(mint_test_token, org, ns, "viewer")
    entry, request_id = await _run(served, viewer, org, ns, f"{ns}/composite/{NAME}")

    assert entry["composite"]["name"] == NAME and entry["composite"]["digest"] == digest
    assert len(entry["composite"]["receipt"]) == 64
    assert entry["params"] == {"topic": "crash"}
    parts = {p["id"]: p for p in entry["parts"]}
    assert list(parts) == ["blockers", "branches", "fixes", "lines"]
    for answered in ("blockers", "branches"):
        part = parts[answered]
        assert part["status"] in ("ok", "partial"), part
        assert len(part["receipt"]) == 64 and part["result"] is not None
    # The namespace holds no document, so the search finds nothing to fetch.
    assert parts["blockers"]["result"]["knowledge"]["results"] == []
    for narrowed in ("fixes", "lines"):
        assert (parts[narrowed]["status"], parts[narrowed]["reason"]) == ("skipped", "input_empty")
        assert parts[narrowed].get("result") is None
    assert [leg["leg"] for leg in entry["coverage"]["legs"]] == [f"part:{p}" for p in parts]

    # A newer version waiting for approval leaves the approved one running.
    admin = token(mint_test_token, org, ns, "admin")
    newer = {**composite_decl(), "org": org, "namespace": ns, "description": "A newer read."}
    pending = await post(served, admin, "knowledge.composite.set", newer)
    assert pending.status_code == 200 and pending.json()["state"] == "pending", pending.text
    again, _ = await _run(served, viewer, org, ns, f"{ns}/composite/{NAME}")
    assert again["composite"]["digest"] == digest

    shown = await _ledger_parts(org, request_id)
    assert shown.startswith("blockers=") and "fixes=skipped:" in shown, shown


async def test_a_composite_the_caller_cannot_run_answers_as_a_missing_operation(
    served: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("comp-hidden"), uuid.uuid4().hex[:6]
    ns_a, ns_b = f"comp-a-{tag}", f"comp-b-{tag}"
    await _approved(served, mint_test_token, org, ns_a)
    outsider = token(mint_test_token, org, ns_b, "viewer")

    def without_op(entry: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in entry.items() if k != "op"}

    held, _ = await _run(served, outsider, org, ns_b, f"{ns_a}/composite/{NAME}")
    nobody, _ = await _run(served, outsider, org, ns_b, f"{ns_a}/composite/never_declared")
    assert without_op(held) == without_op(nobody)
    assert (held["status"], held["reason"]) == ("not_found", "unknown_operation")
    assert "composite" not in held and "parts" not in held
    # A reader of the namespace calling a name nobody approved gets the same entry.
    reader = token(mint_test_token, org, ns_a, "viewer")
    unapproved, _ = await _run(served, reader, org, ns_a, f"{ns_a}/composite/never_declared")
    assert without_op(unapproved) == without_op(nobody)
