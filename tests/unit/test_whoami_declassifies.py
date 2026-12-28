"""`whoami.declassifies`: true only for a caller with labelled outputs to review, never for
every admin and never under the bot rules; false, never a failed `whoami`, while a read it
needs fails. `whoami.publication_requests`: the open publication requests naming the caller,
counted from the org's map of them, which is read once until a request opens or its kind's
watermark moves, never counted into `declassifies`, and never read past a count of 0 when a
read asks which rows the requests let in; the requests naming the caller are checked side by
side, and a read of them that fails admits none and marks the reply the server's."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels, sharing
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, OpenRequest, ReviewNames
from server.core import ch, grant_cache, request_work
from server.operations.base import Role


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"reach": {}, "facts": {}, "names": ReviewNames(), "groups": []}

    async def claims_reach(claims: Any, org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        return state["reach"].get((ns, role), False)

    async def review_names(org: str) -> ReviewNames:
        return state["names"]

    async def org_state(org: str) -> Any:
        return SimpleNamespace(settings=state["facts"])

    async def incarnations(org: str, names: Any) -> dict[str, int]:
        raise AssertionError("whoami read an incarnation for a declassify role")

    async def groups_of(org: str, subject: str) -> list[str]:
        if isinstance(state["groups"], Exception):
            raise state["groups"]
        return list(state["groups"])

    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(namespace_labels, "review_names", review_names)
    monkeypatch.setattr(namespace_labels, "_state", org_state)
    monkeypatch.setattr(namespace_labels, "_incarnations", incarnations)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    return state


AUTH = SimpleNamespace(org="acme", subject="ana")
_REVIEW_NAMES = namespace_labels.review_names


async def test_false_for_an_admin_in_an_org_with_nothing_to_review(world: dict[str, Any]) -> None:
    world["reach"] = {("team", Role.VIEWER): True, ("team", Role.ADMIN): True}
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]


async def test_true_for_a_member_of_a_collections_declassify_group(
    world: dict[str, Any],
) -> None:
    world["names"] = ReviewNames(label_namespaces=frozenset({"legal"}))
    world["facts"] = {"legal": NamespaceLabelFacts(declassify_role="group:reviewers")}
    world["reach"] = {("legal", Role.VIEWER): True}
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]
    world["groups"] = ["group:reviewers"]
    assert await namespace_labels.declassifies(AUTH) is True  # type: ignore[arg-type]


async def test_true_for_the_admin_of_a_target_that_asks_for_review(
    world: dict[str, Any],
) -> None:
    world["names"] = ReviewNames(review=frozenset({"team"}))
    world["reach"] = {("team", Role.ADMIN): True}
    assert await namespace_labels.declassifies(AUTH) is True  # type: ignore[arg-type]


async def test_false_under_the_bot_rules(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    world["names"] = ReviewNames(review=frozenset({"team"}))
    world["reach"] = {("team", Role.ADMIN): True}
    monkeypatch.setattr(namespace_labels, "_bot_of", lambda auth: "sa:bot")
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]


async def test_false_while_the_callers_groups_cannot_be_read(world: dict[str, Any]) -> None:
    world["names"] = ReviewNames(label_namespaces=frozenset({"legal"}))
    world["facts"] = {"legal": NamespaceLabelFacts(declassify_role="group:reviewers")}
    world["reach"] = {("legal", Role.VIEWER): True}
    world["groups"] = RuntimeError("the grant store cannot be read")
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]


async def test_the_orgs_review_names_are_read_once_per_grant_poll(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each `whoami` reads the org's label sets again: the review names are kept
    per org until a change or the grant cache's TTL (`grant_cache.org_value`), so a
    dashboard that polls `whoami` reads them once."""
    loads: list[str] = []

    async def load_review(org: str) -> ReviewNames:
        loads.append(org)
        return ReviewNames(review=frozenset({"team"}))

    monkeypatch.setattr(namespace_labels, "review_names", _REVIEW_NAMES)
    monkeypatch.setattr(namespace_labels, "_load_review", load_review)
    world["reach"] = {("team", Role.ADMIN): True}
    for _ in range(3):
        assert await namespace_labels.declassifies(AUTH) is True  # type: ignore[arg-type]
    assert loads == ["acme"]


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The org's open requests by holder (`held`), with each read of that map counted
    (`loads`), and the caller's spellings."""
    state: dict[str, Any] = {"held": {}, "loads": 0}

    async def load(org: str) -> dict[str, frozenset[str]]:
        state["loads"] += 1
        return dict(state["held"])

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject, f"{subject}@example.com"]

    monkeypatch.setattr(namespace_labels, "_load_open_requests", load)
    monkeypatch.setattr(namespace_labels, "_spellings", spellings)
    grant_cache.clear()
    yield state
    grant_cache.clear()


async def test_publication_requests_counts_those_naming_the_caller_and_not_declassifies(
    world: dict[str, Any], requests: dict[str, Any]
) -> None:
    world["reach"] = {("t", Role.WRITER): True, ("t", Role.VIEWER): True}
    requests["held"] = {"ana@example.com": frozenset({"q1"}), "bea": frozenset({"q2"})}
    assert await namespace_labels.publication_requests(AUTH) == 1  # type: ignore[arg-type]
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]


async def test_the_org_map_is_read_once_until_a_request_opens(
    world: dict[str, Any], requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    inserted: list[Any] = []

    class Client:
        async def insert(self, table: str, rows: Any, **_: Any) -> None:
            inserted.append((table, [r["kind"] for r in rows]))

    monkeypatch.setattr(ch, "get_client", lambda: Client())
    # No poll runs: the mark of every kind is None, and only this process's change drops it.
    monkeypatch.setattr(grant_cache, "_writes", lambda org, kind: None)
    for _ in range(3):
        assert await namespace_labels.publication_requests(AUTH) == 0  # type: ignore[arg-type]
    assert requests["loads"] == 1
    grants_before = grant_cache._generation[("acme", grant_cache.GRANTS)]
    requests["held"] = {"ana": frozenset({"q1"})}
    await grant_cache.changed("acme", kind=namespace_labels.PUBLICATION_REQUESTS)
    assert await namespace_labels.publication_requests(AUTH) == 1  # type: ignore[arg-type]
    assert requests["loads"] == 2
    # The open moves its own kind's watermark and drops no grant map.
    assert inserted == [("loom.acl_versions", [namespace_labels.PUBLICATION_REQUESTS])]
    assert grant_cache._generation[("acme", grant_cache.GRANTS)] == grants_before


async def test_zero_under_the_bot_rules_and_while_the_map_cannot_be_read(
    world: dict[str, Any], requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    requests["held"] = {"ana": frozenset({"q1"})}
    monkeypatch.setattr(namespace_labels, "_bot_of", lambda auth: "sa:bot")
    assert await namespace_labels.publication_requests(AUTH) == 0  # type: ignore[arg-type]
    monkeypatch.setattr(namespace_labels, "_bot_of", lambda auth: "")

    async def unreadable(org: str) -> Any:
        raise RuntimeError("the store cannot be read")

    monkeypatch.setattr(namespace_labels, "_load_open_requests", unreadable)
    assert await namespace_labels.publication_requests(AUTH) == 0  # type: ignore[arg-type]


async def test_a_caller_named_in_no_request_reads_no_request_row(
    world: dict[str, Any], requests: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_client() -> Any:
        raise AssertionError("a caller named in no request issues no request statement")

    async def check(org: str, request: Any) -> bool:
        return True

    monkeypatch.setattr(ch, "get_client", no_client)
    monkeypatch.setattr(namespace_labels, "_request_check", check)
    set_current_auth(
        AuthInfo(
            subject="ana",
            org="acme",
            namespaces=("t",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        assert await namespace_labels.requested_rows("acme") == {}
        assert requests["loads"] == 1
    finally:
        set_current_auth(None)


# Fails when the requests naming the caller are checked one after another, each waiting for
# the reads of the one before, or when a request the caller no longer passes is kept.
async def test_the_requests_naming_the_caller_are_checked_side_by_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = [OpenRequest(f"q{n}", "t~derived", f"m{n}", 7, "c" * 64, "t", "x", 0) for n in range(3)]
    started: list[str] = []
    every_one = asyncio.Event()

    async def open_requests_for(org: str, subject: str) -> list[OpenRequest]:
        return found

    async def check(org: str, request: OpenRequest) -> bool:
        started.append(request.request_id)
        if len(started) == len(found):
            every_one.set()
        await asyncio.wait_for(every_one.wait(), timeout=5)
        return request.request_id != "q1"

    monkeypatch.setattr(namespace_labels, "open_requests_for", open_requests_for)
    monkeypatch.setattr(namespace_labels, "_request_check", check)
    set_current_auth(
        AuthInfo(
            subject="ana",
            org="acme",
            namespaces=("t",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        got = await namespace_labels.requested("acme")
    finally:
        set_current_auth(None)
    assert [r.request_id for r in got.requests] == ["q0", "q2"]
    assert set(got.rows) == {"t~derived"} and len(got.rows["t~derived"]) == 2


async def test_requests_that_cannot_be_read_admit_none_as_the_server_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the requests naming the caller is not marked: a row the
    caller reads only through one then answers as missing, counted as the caller's miss."""

    async def unread(org: str, subject: str) -> list[OpenRequest]:
        raise RuntimeError("the store cannot be read")

    async def check(org: str, request: OpenRequest) -> bool:
        return True

    monkeypatch.setattr(namespace_labels, "open_requests_for", unread)
    monkeypatch.setattr(namespace_labels, "_request_check", check)
    set_current_auth(
        AuthInfo(
            subject="ana",
            org="acme",
            namespaces=("t",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    request_work.begin()
    try:
        got = await namespace_labels.requested("acme")
    finally:
        set_current_auth(None)
    assert got.requests == () and got.rows == {}
    assert fail_closed.answered_unverified()
