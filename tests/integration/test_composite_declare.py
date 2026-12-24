"""Composite reads on the test's own ClickHouse, through the real HTTP router in this
process on a server that requires a token: a namespace admin's dry run writes nothing and
a set stores one pending version, audited by name and digest, which a person approves, and
which the namespace's readers then list and `knowledge.get` reads as a catalogue card,
until a removal retires it; an approved one's index line is a catalogue hit of a search
for its name; an agent's approve is refused, and an approve over MCP is refused with where
a person approves; and the admin of another namespace reads each op on a declared name as
on a name nobody declared, leaving the rows as they were."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Any

from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_composite import CompositeSetInput
from server.knowledge.domain import composites as dom
from server.knowledge.store.composites import CompositeRow
from server.settings import settings
from tests.fixtures.composite_decl import composite_decl
from tests.integration._catalog import mcp_request
from tests.integration._catalog import served as served  # the fixture
from tests.integration._eventually import eventually
from tests.integration._live_targets import post, token
from tests.integration._resources import unique_org


def _person(mint: Any, org: str, ns: str) -> str:
    """A person's admin token on `ns`."""
    return mint(
        org=org,
        namespaces=[ns],
        roles=["admin"],
        subject=f"ada-{ns}@example.com",
        is_service_account=False,
    )


def _declaration(org: str, ns: str, **changes: Any) -> dict[str, Any]:
    return {**composite_decl(), "org": org, "namespace": ns, **changes}


async def _stored(org: str, ns: str) -> list[CompositeRow]:
    """Each stored row of `blocker_fixes` in the namespace, newest version per key."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import composites

    with own_write_reads():
        return await composites.rows(org, ns, "blocker_fixes")


async def _rows(org: str, ns: str) -> list[tuple[str, str, int]]:
    """(digest, state, version) of each stored row of the namespace, newest version per key."""
    return sorted((r.digest, r.state, r.version) for r in await _stored(org, ns))


async def _audited(
    served: Any, bearer: str, org: str, ns: str, op: str, **match: Any
) -> dict[str, Any] | None:
    """The subject of the namespace's audit row of `op` that holds `match`, once it lands."""

    async def found() -> dict[str, Any] | None:
        body = {"org": org, "namespace": ns, "event_type": op, "limit": 100}
        r = await post(served, bearer, "audit.list", body)
        assert r.status_code == 200, r.text[:300]
        subjects = [json.loads(row["subject"]) for row in r.json()["rows"]]
        return next((s for s in subjects if match.items() <= s.items()), None)

    return await eventually(found, description=f"an audit row of {op} with {match}")


async def _declared(served: Any, mint: Any, label: str) -> tuple[str, str, str, str]:
    """An org whose namespace A holds the pending composite read `blocker_fixes`, and a
    namespace B beside it: (org, A, B, the pending digest)."""
    org, tag = unique_org(label), uuid.uuid4().hex[:6]
    ns_a, ns_b = f"comp-a-{tag}", f"comp-b-{tag}"
    admin_a = token(mint, org, ns_a, "admin")
    r = await post(served, admin_a, "knowledge.composite.set", _declaration(org, ns_a))
    assert r.status_code == 200, r.text[:500]
    assert r.json()["state"] == "pending" and r.json()["stored"] is True
    return org, ns_a, ns_b, r.json()["digest"]


async def test_a_declared_composite_is_approved_by_a_person_and_served_as_a_card(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("comp-flow"), f"comp-{uuid.uuid4().hex[:6]}"
    admin = token(mint_test_token, org, ns, "admin")
    viewer = token(mint_test_token, org, ns, "viewer")
    person = _person(mint_test_token, org, ns)

    dry = await post(served, admin, "knowledge.composite.set", _declaration(org, ns, dry_run=True))
    assert dry.status_code == 200, dry.text[:500]
    assert dry.json()["stored"] is False and dry.json()["state"] is None
    assert dry.json()["waves"] == [["blockers", "branches"], ["fixes"], ["lines"]]
    assert all(p["valid"] for p in dry.json()["parts"])
    assert await _rows(org, ns) == []

    digest = dry.json()["digest"]
    before = naive_utc_now_ms()
    stored = await post(served, admin, "knowledge.composite.set", _declaration(org, ns))
    assert stored.status_code == 200, stored.text[:500]
    assert (stored.json()["digest"], stored.json()["state"]) == (digest, "pending")
    # The row as ClickHouse holds it: the canonical declaration under the namespace's
    # identity, naming no person, not approved yet.
    [row] = await _stored(org, ns)
    decl = dom.parse(
        CompositeSetInput.model_validate(_declaration(org, ns)).model_dump(),
        max_parts=settings.knowledge_composite_max_parts,
    )
    assert row == CompositeRow(
        org=org,
        namespace=ns,
        name="blocker_fixes",
        digest=digest,
        description=composite_decl()["description"],
        declaration=dom.declaration_json(decl),
        state="pending",
        set_at=row.set_at,
        approved_at=None,
        version=row.version,
        agent="-",
        user_id="-",
        session_id="-",
    )
    assert before <= row.set_at <= naive_utc_now_ms()
    # The audit row names the version, never its description or a part's request.
    audited = await _audited(served, admin, org, ns, "knowledge.composite.set", dry_run=False)
    assert audited == {
        "name": "blocker_fixes",
        "digest": digest,
        "state": "pending",
        "dry_run": False,
        "parts": 4,
    }
    # A viewer lists nothing pending: the pending versions are a namespace admin's.
    listed = await post(served, viewer, "knowledge.composite.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200 and listed.json()["composites"] == [], listed.text[:300]

    approve = {"org": org, "namespace": ns, "name": "blocker_fixes", "digest": digest}
    refused = await post(served, admin, "knowledge.composite.approve", approve)
    assert refused.status_code == 403, refused.text[:300]
    before = naive_utc_now_ms()
    approved = await post(served, person, "knowledge.composite.approve", approve)
    assert approved.status_code == 200, approved.text[:500]
    assert approved.json()["changed"] is True
    # The next version of the same row: only its state and approval time change.
    [now] = await _stored(org, ns)
    assert now.approved_at is not None and before <= now.approved_at <= naive_utc_now_ms()
    assert now.version > row.version
    assert now == replace(row, state="approved", approved_at=now.approved_at, version=now.version)

    listed = await post(served, viewer, "knowledge.composite.list", {"org": org, "namespace": ns})
    [entry] = listed.json()["composites"]
    assert (entry["name"], entry["digest"], entry["state"]) == ("blocker_fixes", digest, "approved")
    assert entry["example"]["op"] == f"{ns}/composite/blocker_fixes"
    uri = f"catalog://{ns}/composite/blocker_fixes"
    get = {"org": org, "namespace": ns, "source_uri": uri}
    card = await post(served, viewer, "knowledge.get", get)
    assert card.status_code == 200 and card.json()["found"] is True, card.text[:300]
    assert card.json()["content"].startswith("# blocker_fixes\n")

    gone = await post(
        served,
        admin,
        "knowledge.composite.remove",
        {"org": org, "namespace": ns, "name": "blocker_fixes"},
    )
    assert gone.status_code == 200 and gone.json()["removed"] == [digest], gone.text[:300]
    listed = await post(served, viewer, "knowledge.composite.list", {"org": org, "namespace": ns})
    assert listed.json()["composites"] == []
    assert [(d, state) for d, state, _ in await _rows(org, ns)] == [(digest, "removed")]


async def _same_as_missing(served: Any, bearer: str, op: str, body: dict[str, Any]) -> None:
    """`op` from `bearer` on A's declared name answers as on a name nobody declared, and
    A's rows are unchanged."""
    org, ns = body["org"], body["namespace"]
    before = await _rows(org, ns)
    theirs = await post(served, bearer, op, body)
    absent = await post(served, bearer, op, {**body, "name": "never_declared"})
    assert theirs.status_code == absent.status_code == 403, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == absent.json()["detail"]["code"]
    assert theirs.json()["detail"]["message"] == absent.json()["detail"]["message"]
    assert "blocker_fixes" not in theirs.text
    assert await _rows(org, ns) == before


async def test_knowledge_composite_set_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """B's admin declaring a version of A's composite is refused as for a name nobody
    declared there, and A's pending version stays the one stored."""
    org, ns_a, ns_b, _ = await _declared(served, mint_test_token, "comp-leak-set")
    body = _declaration(org, ns_a, description="Blocker issues of a topic, rewritten.")
    await _same_as_missing(
        served, token(mint_test_token, org, ns_b, "admin"), "knowledge.composite.set", body
    )


async def test_knowledge_composite_list_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """B's admin listing A's composite reads by name is refused as for a name nobody
    declared there."""
    org, ns_a, ns_b, _ = await _declared(served, mint_test_token, "comp-leak-list")
    body = {"org": org, "namespace": ns_a, "name": "blocker_fixes", "include_pending": True}
    await _same_as_missing(
        served, token(mint_test_token, org, ns_b, "admin"), "knowledge.composite.list", body
    )


async def test_knowledge_composite_approve_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """A person who is B's admin approving A's pending digest is refused as for a name
    nobody declared there, and A's version stays pending."""
    org, ns_a, ns_b, digest = await _declared(served, mint_test_token, "comp-leak-approve")
    body = {"org": org, "namespace": ns_a, "name": "blocker_fixes", "digest": digest}
    await _same_as_missing(
        served, _person(mint_test_token, org, ns_b), "knowledge.composite.approve", body
    )
    assert [state for _, state, _ in await _rows(org, ns_a)] == ["pending"]


async def test_knowledge_composite_remove_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """B's admin removing A's pending digest is refused as for a name nobody declared
    there, and A's version stays pending."""
    org, ns_a, ns_b, digest = await _declared(served, mint_test_token, "comp-leak-remove")
    body = {"org": org, "namespace": ns_a, "name": "blocker_fixes", "digest": digest}
    await _same_as_missing(
        served, token(mint_test_token, org, ns_b, "admin"), "knowledge.composite.remove", body
    )
    assert [state for _, state, _ in await _rows(org, ns_a)] == ["pending"]


async def test_an_approved_composite_is_a_catalogue_hit_for_its_name(
    served: Any, mint_test_token: Any
) -> None:
    """The index line of an approved composite read is a `search.query` catalogue hit for
    its name, whose `next` reads its card."""
    from server.knowledge.app import catalog_section

    org, ns, _, digest = await _declared(served, mint_test_token, "comp-search")
    approve = {"org": org, "namespace": ns, "name": "blocker_fixes", "digest": digest}
    approved = await post(
        served, _person(mint_test_token, org, ns), "knowledge.composite.approve", approve
    )
    assert approved.status_code == 200, approved.text[:500]
    # The approval's own refresh may hold the index lease: this one waits for it.
    assert await catalog_section.refresh_index(
        org, ns, wait_s=float(catalog_section.INDEX_LEASE_TTL_S)
    )

    viewer = token(mint_test_token, org, ns, "viewer")
    body = {"org": org, "namespace": ns, "query": "blocker_fixes", "sections": ["catalog"]}
    r = await post(served, viewer, "search.query", body)
    assert r.status_code == 200, r.text[:500]
    [hit] = [h for h in r.json()["catalog"]["results"] if h["type"] == "composite"]
    assert (hit["name"], hit["namespace"]) == ("blocker_fixes", ns)
    assert hit["next"]["op"] == "knowledge.get"
    assert hit["next"]["arguments"]["source_uri"] == f"catalog://{ns}/composite/blocker_fixes"


async def test_on_mcp_an_approval_is_refused_and_says_where_a_person_approves(
    served: Any, mint_test_token: Any
) -> None:
    """A person's `loom_op` call of `knowledge.composite.approve` is refused as an op kept
    off MCP, naming the Catalogue tab and the CLI, and the version stays pending."""
    from server.transport.mcp_op import PERSON_DECISION, hidden_refusal

    org, ns, _, digest = await _declared(served, mint_test_token, "comp-mcp")
    op = "knowledge.composite.approve"
    call = {
        "name": "loom_op",
        "arguments": {
            "op": op,
            "arguments": {"org": org, "namespace": ns, "name": "blocker_fixes", "digest": digest},
        },
    }
    r = await mcp_request(served, _person(mint_test_token, org, ns), "tools/call", call, "")
    result = r.json()["result"]
    assert result["isError"] is True, str(result)[:500]
    refused = result["structuredContent"]
    expected = hidden_refusal(op, None)
    assert expected is not None and refused["code"] == "OP_NOT_ON_MCP", refused
    assert refused["instead"] == expected["instead"], refused
    assert refused["instead"].startswith(f"{PERSON_DECISION}: "), refused
    assert "Catalogue" in refused["instead"] and "loom call" in refused["instead"], refused
    assert [state for _, state, _ in await _rows(org, ns)] == ["pending"]
