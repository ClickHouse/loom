"""Composite reads on the test's own ClickHouse, through the real HTTP router in this
process on a server that requires a token: a namespace admin's dry run writes nothing and
a set stores one pending version, which a person approves, and which the namespace's
readers then list and `knowledge.get` reads as a catalogue card, until a removal retires
it; an agent's approve is refused; and the admin of another namespace reads each op on a
declared name as on a name nobody declared, leaving the rows as they were."""

from __future__ import annotations

import uuid
from typing import Any

from tests.fixtures.composite_decl import composite_decl
from tests.integration._catalog import served as served  # the fixture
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


async def _rows(org: str, ns: str) -> list[tuple[str, str, int]]:
    """(digest, state, version) of each stored row of the namespace, newest version per key."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import composites

    with own_write_reads():
        rows = await composites.rows(org, ns, "blocker_fixes")
    return sorted((r.digest, r.state, r.version) for r in rows)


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
    stored = await post(served, admin, "knowledge.composite.set", _declaration(org, ns))
    assert stored.status_code == 200, stored.text[:500]
    assert (stored.json()["digest"], stored.json()["state"]) == (digest, "pending")
    # A viewer lists nothing pending: the pending versions are a namespace admin's.
    listed = await post(served, viewer, "knowledge.composite.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200 and listed.json()["composites"] == [], listed.text[:300]

    approve = {"org": org, "namespace": ns, "name": "blocker_fixes", "digest": digest}
    refused = await post(served, admin, "knowledge.composite.approve", approve)
    assert refused.status_code == 403, refused.text[:300]
    approved = await post(served, person, "knowledge.composite.approve", approve)
    assert approved.status_code == 200, approved.text[:500]
    assert approved.json()["changed"] is True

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
