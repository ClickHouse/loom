"""The public principal: every caller holds it, and its grant opens the shared collection
it names, at most to read, and none of that collection's children. Fake grant maps."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core import grant_cache, pg
from server.core.ch import sequential_reads_active
from server.core.grant_cache import GrantMap
from server.core.principals import EVERYONE, PUBLIC
from server.identity.store import grants as grants_store
from server.operations.base import Role, grant_rank
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
PARENT, CHILD = "col-p", "col-p-docs"
VIEWER, ADMIN = grant_rank("viewer"), grant_rank("admin")


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "tree": sharing.Tree(parent={PARENT: "", CHILD: PARENT}),
        "groups": {},
        "grants": {},
    }

    async def _tree(o: str) -> sharing.Tree:
        return state["tree"]

    async def _groups(o: str, subject: str) -> list[str]:
        return state["groups"].get(subject, [])

    async def _map(o: str, subject: str) -> GrantMap:
        return GrantMap(ranks=state["grants"].get(subject, {}))

    monkeypatch.setattr(sharing, "tree", _tree)
    monkeypatch.setattr(sharing, "groups_of", _groups)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    return state


def _member(**fields: Any) -> AuthInfo:
    return AuthInfo(
        subject="bob@example.com",
        org=ORG,
        namespaces=(),
        roles=(Role.WRITER,),
        is_service_account=False,
        **fields,
    )


def _roles(auth: AuthInfo) -> dict[str, Role | None]:
    return asyncio.run(sharing.roles(auth, ORG, [PARENT, CHILD]))


def test_public_on_a_parent_opens_the_parent_alone() -> None:
    maps: list[GrantMap] = []
    own = [GrantMap(ranks={PARENT: VIEWER})]
    assert sharing._best(maps, [PARENT], own) is Role.VIEWER
    assert sharing._best(maps, [CHILD, PARENT], own) is None


@pytest.mark.parametrize("rank", [VIEWER, ADMIN])
def test_a_public_grant_reads_at_most_viewer(org: dict[str, Any], rank: int) -> None:
    org["grants"] = {PUBLIC: {PARENT: rank}}
    assert _roles(_member()) == {PARENT: Role.VIEWER, CHILD: None}
    assert asyncio.run(sharing.granted_role(ORG, "bob@example.com", PARENT)) is Role.VIEWER


def test_everyone_on_a_parent_still_reaches_its_child(org: dict[str, Any]) -> None:
    org["grants"] = {EVERYONE: {PARENT: VIEWER}}
    assert _roles(_member()) == {PARENT: Role.VIEWER, CHILD: Role.VIEWER}


def test_a_group_ignores_the_parent_s_public_grant(org: dict[str, Any]) -> None:
    org["grants"] = {PUBLIC: {PARENT: VIEWER}}
    assert asyncio.run(sharing.granted_role(ORG, "group:g", CHILD)) is None
    assert asyncio.run(sharing.granted_role(ORG, "group:g", PARENT)) is Role.VIEWER


@pytest.mark.parametrize(
    "token",
    [
        # An answer token, as `delegate` mints it for a person's question.
        {"subject": "bob@example.com", "creator": "bob@example.com"},
        # A delegation token: a bot reads as the person.
        {"subject": "bob@example.com", "creator": "bob@example.com", "act": "sa:helper"},
        # A strict acting-for token.
        {"subject": "bob@example.com", "creator": "sa:caller", "impersonated_by": "sa:caller"},
    ],
    ids=["answer", "delegation", "strict"],
)
def test_a_child_token_reads_a_public_collection_its_creator_holds_nothing_on(
    org: dict[str, Any], token: dict[str, str]
) -> None:
    org["grants"] = {PUBLIC: {PARENT: VIEWER}}
    child = AuthInfo(
        org=ORG,
        roles=(),
        is_service_account=False,
        namespaces=(PARENT, CHILD),
        ns_roles=((PARENT, "viewer"), (CHILD, "viewer")),
        **token,
    )
    assert _roles(child) == {PARENT: Role.VIEWER, CHILD: None}


def test_readable_lists_the_public_collection_and_not_its_child(org: dict[str, Any]) -> None:
    org["grants"] = {PUBLIC: {PARENT: VIEWER}}
    found = asyncio.run(sharing.readable(_member(), ORG))
    assert PARENT in found and CHILD not in found


def test_a_public_row_outside_the_shared_tree_counts_for_nothing(org: dict[str, Any]) -> None:
    personal = "col-me-0123"
    org["grants"] = {PUBLIC: {personal: VIEWER, "team-notes": VIEWER}}
    found = asyncio.run(sharing.audience_collections(ORG, [PUBLIC]))
    assert found == set()


def test_a_grant_listing_counts_a_public_row_as_shared() -> None:
    assert f"'{PUBLIC}'" in grants_store._SHARED_WIDER
    assert f"'{PUBLIC}'" in grants_store._PG_SHARED_WIDER


def test_a_lineage_s_reach_counts_public_on_the_collection_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `reach_map` counts a public grant on an ancestor toward a collection
    under it, or one on the collection above viewer: the journal of a move would then
    record the public reaching rows the read rule never serves it."""
    rows = [
        {"namespace": PARENT, "subject": PUBLIC, "rank": VIEWER},
        {"namespace": PARENT, "subject": "user:ada@example.com", "rank": ADMIN},
        {"namespace": CHILD, "subject": "user:ada@example.com", "rank": VIEWER},
        {"namespace": CHILD, "subject": "user:bo@example.com", "rank": 0},
    ]
    sequential: list[bool] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        return [r for r in rows if r["namespace"] in params["lineage"]]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordingCH().on("loom.namespace_grants", answer).install(monkeypatch)
    assert asyncio.run(sharing.reach_map(ORG, [CHILD, PARENT])) == {"user:ada@example.com": ADMIN}
    rows.append({"namespace": PARENT, "subject": "Public", "rank": ADMIN})
    assert asyncio.run(sharing.reach_map(ORG, [PARENT])) == {
        PUBLIC: VIEWER,
        "Public": VIEWER,
        "user:ada@example.com": ADMIN,
    }
    sql = ch.calls[0].sql
    assert "FINAL" in sql and "revoked_at IS NULL AND status = 'active'" in sql
    assert ch.calls[0].params == {"org": ORG, "lineage": [CHILD, PARENT]}
    assert sequential == [True, True]
    assert asyncio.run(sharing.reach_map(ORG, [])) == {} and len(ch.calls) == 2


def test_a_lineage_s_reach_reads_the_postgres_head(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, args))
        return [
            {"namespace": PARENT, "subject": EVERYONE, "rank": VIEWER},
            {"namespace": PARENT, "subject": PUBLIC, "rank": VIEWER},
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    assert asyncio.run(sharing.reach_map(ORG, [CHILD, PARENT])) == {EVERYONE: VIEWER}
    ((sql, args),) = calls
    assert "namespace = ANY($2::text[])" in sql
    assert args == (ORG, [CHILD, PARENT])


def test_a_move_journals_no_reach_of_the_public_under_a_public_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reach `collection.move` journals for each parent counts the public's
    grant on the parent toward the moved collection, or leaves out the collection's own
    grants: a move under a collection granted to the public would then record the public
    reaching the moved one, which the read rule never serves it, and a detach would miss
    what the collection keeps of its own."""
    from server.core import governance_fields
    from server.identity.app import collections

    q, d, open_only = "col-q", "col-d", "col-open"
    rows = [
        {"namespace": q, "subject": PUBLIC, "rank": VIEWER},
        {"namespace": q, "subject": EVERYONE, "rank": VIEWER},
        {"namespace": open_only, "subject": PUBLIC, "rank": VIEWER},
        {"namespace": d, "subject": "group:g", "rank": ADMIN},
    ]
    tree = sharing.Tree(parent={q: "", open_only: "", d: ""})

    async def load_tree(org: str) -> sharing.Tree:
        return tree

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [r for r in rows if r["namespace"] in params["lineage"]]

    monkeypatch.setattr(sharing, "load_tree", load_tree)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    RecordingCH().on("loom.namespace_grants", answer).install(monkeypatch)
    rule = governance_fields.GOVERNED_FIELDS[("loom.collections", "parent")]

    def moved(old: str, new: str) -> tuple[Any, Any, set[str]]:
        stored, row = asyncio.run(
            collections._moved(
                ORG, {"namespace": d, "parent": old}, {"namespace": d, "parent": new}
            )
        )
        effects, _ = governance_fields.effect_of(rule, stored["parent"], row["parent"])
        return stored["parent"], row["parent"], effects

    own = {"group:g": ADMIN}
    assert moved("", q) == (("", own), (q, {**own, EVERYONE: VIEWER}), {"widening"})
    assert moved(q, "") == ((q, {**own, EVERYONE: VIEWER}), ("", own), {"restrictive"})
    assert moved("", open_only) == (("", own), (open_only, own), set())
    # The collection's own public grant stands, the same, on both sides.
    rows.append({"namespace": d, "subject": PUBLIC, "rank": VIEWER})
    before, after, effects = moved("", q)
    assert before[1][PUBLIC] == after[1][PUBLIC] == VIEWER and effects == {"widening"}
