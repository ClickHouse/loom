"""A namespace that denies person grouping, against a ClickHouse server, through the
application in this process over HTTP with sign-in required: `namespace.register` stores
`deny` and `namespace.get` reads it back; a `knowledge.search` that counts a person field,
and a `knowledge.query` facets plan that groups by one, are then refused with
`person_grouping_denied`, and a `search.query` that counts one answers the refusal as its
knowledge section's error and serves its memory section, each leaving an audit row that
`audit.list` shows with the op and the fields and no person; a filter by one person, the counts of another field and a
`count_distinct` over the person field are still served; and setting `allow` again serves
the person counts. A collection's admin sets `deny` through `collection.settings_set` and
`collection.list` reads it back; a viewer setting the field gets the op's refusal; and a
search over two namespaces, one denying, names only that one. Under the Postgres
authority the setting is written to and read from the registry's head.

A defect these fail on: a policy read the store refuses, a stored `deny` the read does not
see, a count or group-by over a person field served where it is denied, a refusal of a
filter by one person or of an aggregate, an audit row that names a person or not the op,
a refusal naming a namespace that allows grouping, and a setting a viewer may change. The
statement shapes and the refusal's fields are the unit tests' (`test_facet_grouping.py`).
Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.principals import COLLECTION_PREFIX
from tests.integration._facet_app import Caller, facet, facet_app, synced
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

OWNER = "it@example.com"
FACETS = [facet("assignee", "person"), facet("component", "keyword")]
# {item: its assignee and component}
ITEMS = {"1": ("u-ana", "A"), "2": ("u-bo", "A"), "3": ("u-ana", "B")}
REFUSED = "knowledge.person_grouping_refused"
BY_ASSIGNEE = {
    "datasets": [{"kind": "facets", "fields": ["assignee"]}],
    "group_by": [{"column": {"column": "assignee"}}],
    "aggregates": [{"fn": "count", "name": "items"}],
}
PEOPLE = {
    "datasets": [{"kind": "facets", "fields": ["assignee"]}],
    "aggregates": [{"fn": "count_distinct", "column": {"column": "assignee"}, "name": "people"}],
}


def _tag() -> str:
    return uuid.uuid4().hex[:6]


async def _world(ch_client: Any, org: str, ns: str, admin: str = "") -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    items = {
        f"{ns}/{item}": {
            "assignee": assignee,
            "component": component,
            "modified": now.replace(second=i).isoformat(),
        }
        for i, (item, (assignee, component)) in enumerate(ITEMS.items())
    }
    await synced(ch_client, org, ns, FACETS, items, admin=admin)


def _person(
    client: httpx.AsyncClient, org: str, ns: str, mint: Any, role: str, subject: str = ""
) -> Caller:
    """A person of `org` holding `role` in `ns`: the owner as an admin, else `subject` or
    a new viewer."""
    token = mint(
        org=org,
        namespaces=[ns],
        roles=[role],
        subject=OWNER if role == "admin" else subject or f"viewer-{_tag()}@example.com",
        is_service_account=False,
    )
    return Caller(client, org, ns, token)


def _creator(client: httpx.AsyncClient, org: str, col: str, mint: Any) -> Caller:
    """The owner, as the person who creates the collection `col` and so administers it."""
    token = mint(
        org=org,
        namespaces=["*"],
        roles=["admin", "writer"],
        subject=OWNER,
        is_service_account=False,
    )
    return Caller(client, org, col, token)


async def _grouping(admin: Caller, policy: str) -> None:
    """`namespace.register` as the namespace's owner setting its person grouping, and the
    value `namespace.get` reads back."""
    await admin.ok("namespace.register", owner_email=OWNER, facet_person_grouping=policy)
    assert (await admin.ok("namespace.get"))["facet_person_grouping"] == policy


async def _refusal_rows(ch_client: Any, admin: Caller) -> list[tuple[str, dict[str, Any]]]:
    """(namespace, subject) of each refused-grouping row `audit.list` shows the admin."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = (await admin.ok("audit.list", event_type=REFUSED))["rows"]
    return [(r["namespace"], json.loads(r["subject"])) for r in rows]


def _uris(found: dict[str, Any]) -> list[str]:
    return sorted(h["source_uri"].rsplit("/", 1)[-1] for h in found["results"])


async def test_a_denying_namespace_refuses_person_grouping_and_keeps_the_filter(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("person-grouping"), f"crashes-{_tag()}"
    async with facet_app(monkeypatch) as client:
        admin = _person(client, org, ns, mint_test_token, "admin")
        viewer = _person(client, org, ns, mint_test_token, "viewer")
        await _grouping(admin, "deny")
        await _world(ch_client, org, ns)
        search = {"query": "checkout", "namespace_scope": "this", "top_k": 10}

        counted = await viewer.refused(
            "knowledge.search", 422, **search, facet_counts=["assignee", "component"]
        )
        grouped = await viewer.refused("knowledge.query", 422, **BY_ASSIGNEE)
        across = await viewer.ok("search.query", **search, facet_counts=["assignee"])
        one = await viewer.ok(
            "knowledge.search", **search, facets={"assignee": "u-ana"}, facet_counts=["component"]
        )
        people = await viewer.ok("knowledge.query", **PEOPLE)
        rows = await _refusal_rows(ch_client, admin)
        await _grouping(admin, "allow")
        served = await viewer.ok("knowledge.search", **search, facet_counts=["assignee"])
        served_groups = await viewer.ok("knowledge.query", **BY_ASSIGNEE)

    for refusal in (counted, grouped):
        assert (refusal["reason"], refusal["fields"], refusal["denied_in"]) == (
            "person_grouping_denied",
            ["assignee"],
            [ns],
        ), refusal
    assert across["knowledge"]["error"].startswith(
        f"VALIDATION_FAILED: grouping by the person facet 'assignee' is denied in '{ns}'"
    ), across["knowledge"]
    legs = {leg["leg"]: leg for leg in across["coverage"]["legs"]}
    assert (legs["knowledge"]["state"], legs["knowledge"]["reason"]) == (
        "unavailable",
        "VALIDATION_FAILED",
    )
    assert "error" not in across["memory"] and legs["memory"]["state"] != "unavailable"
    assert _uris(one) == ["1", "3"]
    assert one["facet_counts"]["component"]["values"] == [
        {"value": "A", "count": 1},
        {"value": "B", "count": 1},
    ]
    assert people["rows"] == [[2]]
    assert sorted(rows, key=lambda r: r[1]["op"]) == [
        (ns, {"op": "knowledge.query", "fields": ["assignee"]}),
        (ns, {"op": "knowledge.search", "fields": ["assignee"]}),
        (ns, {"op": "search.query", "fields": ["assignee"]}),
    ]
    assert "u-ana" not in str(rows) and "u-bo" not in str(rows)
    assert [v["count"] for v in served["facet_counts"]["assignee"]["values"]] == [2, 1]
    assert sorted(row[-1] for row in served_groups["rows"]) == [1, 2]


async def test_a_collection_admin_denies_it_and_a_viewer_cannot_change_it(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, tag = unique_org("person-grouping-col"), _tag()
    ns, col, reader = f"crashes-{tag}", f"{COLLECTION_PREFIX}{tag}", f"reader-{tag}@example.com"
    async with facet_app(monkeypatch) as client:
        creator = _creator(client, org, col, mint_test_token)
        await creator.ok("collection.create")
        await creator.ok("grants.create", subject=reader, role="viewer")
        await _world(ch_client, org, col, admin=OWNER)
        viewer = _person(client, org, col, mint_test_token, "viewer", reader)
        refused_set = await viewer.refused(
            "collection.settings_set", 403, facet_person_grouping="deny"
        )
        await creator.ok("collection.settings_set", facet_person_grouping="deny")
        listed = await creator.ok("collection.list")
        refusal = await viewer.refused(
            "knowledge.search",
            422,
            query="checkout",
            namespace_scope="this",
            facet_counts=["assignee"],
        )

        ns_viewer = _person(client, org, ns, mint_test_token, "viewer")
        ns_admin = _person(client, org, ns, mint_test_token, "admin")
        await ns_admin.ok("namespace.register", owner_email=OWNER)
        refused_register = await ns_viewer.refused(
            "namespace.register", 403, owner_email=OWNER, facet_person_grouping="deny"
        )
        kept = await ns_admin.ok("namespace.get")

    assert refused_set["code"] == "AUTH_INSUFFICIENT", refused_set
    [entry] = [c for c in listed["collections"] if c["namespace"] == col]
    assert entry["facet_person_grouping"] == "deny"
    assert (refusal["reason"], refusal["denied_in"]) == ("person_grouping_denied", [col])
    assert refused_register["code"] == "AUTH_INSUFFICIENT", refused_register
    assert kept["facet_person_grouping"] == "allow"


async def test_a_search_over_two_namespaces_names_only_the_denying_one(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, tag = unique_org("person-grouping-two"), _tag()
    denying, allowing = f"crashes-{tag}", f"builds-{tag}"
    async with facet_app(monkeypatch) as client:
        admin = _person(client, org, denying, mint_test_token, "admin")
        await _grouping(admin, "deny")
        await _world(ch_client, org, denying)
        await _world(ch_client, org, allowing)
        both = Caller(
            client,
            org,
            allowing,
            mint_test_token(
                org=org,
                namespaces=[allowing, denying],
                roles=["viewer"],
                subject=f"reader-{tag}@example.com",
                is_service_account=False,
            ),
        )
        refusal = await both.refused(
            "knowledge.search",
            422,
            query="checkout",
            namespaces=[denying],
            facet_counts=["assignee"],
        )
        alone = await both.ok(
            "knowledge.search", query="checkout", namespace_scope="this", facet_counts=["assignee"]
        )
        rows = await _refusal_rows(ch_client, admin)

    assert (refusal["fields"], refusal["denied_in"]) == (["assignee"], [denying])
    assert allowing not in json.dumps(refusal)
    assert [v["count"] for v in alone["facet_counts"]["assignee"]["values"]] == [2, 1]
    assert rows == [(denying, {"op": "knowledge.search", "fields": ["assignee"]})]


async def test_the_policy_holds_under_the_postgres_authority(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`namespace.register` and `collection.settings_set` write the setting to the
    registry's head, `namespace.get` and `collection.list` read it back, and the read that
    decides a refusal reads it there: a count over a person field is refused, naming the
    namespace and the collection, and one with no row denies nothing."""
    from server.core import pg
    from server.core.errors import ValidationError
    from server.identity.store import namespaces as namespaces_repo
    from server.knowledge.app import facet_reads

    if not pg.enabled():
        pytest.skip("runs under the Postgres authority")
    org, tag = unique_org("person-grouping-pg"), _tag()
    ns, col, unregistered = f"crashes-{tag}", f"{COLLECTION_PREFIX}{tag}", f"new-{tag}"
    async with facet_app(monkeypatch) as client:
        await _grouping(_person(client, org, ns, mint_test_token, "admin"), "deny")
        creator = _creator(client, org, col, mint_test_token)
        await creator.ok("collection.create")
        await creator.ok("collection.settings_set", facet_person_grouping="deny")
        listed = await creator.ok("collection.list")
        head = await namespaces_repo.person_grouping(org, [ns, col, unregistered])
        with pytest.raises(ValidationError) as refused:
            await facet_reads.refuse_person_grouping(
                org,
                [ns, col, unregistered],
                ["assignee"],
                {"assignee": frozenset({"person"})},
            )

    [entry] = [c for c in listed["collections"] if c["namespace"] == col]
    assert entry["facet_person_grouping"] == "deny"
    assert head == {ns: "deny", col: "deny"}
    assert refused.value.extra == {
        "reason": "person_grouping_denied",
        "fields": ["assignee"],
        "denied_in": sorted((ns, col)),
    }
