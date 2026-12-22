"""A live read under an audience: the caller's reach names it and is narrowed by it, its
principal differs from the same token's for the caller alone, and a namespace the audience
does not read is refused before any grant is read."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import reach
from server.auth.context import principal_of
from server.live.app import broker
from server.operations.base import Role
from tests.unit.principals import principal

ORG = "acme"


def _group() -> reach.Reach:
    return reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


def test_the_reach_is_narrowed_by_the_bound_audience() -> None:
    auth = principal("viewer", subject="sa:reader")
    alone = broker.request_reach(auth)
    with reach.bound(_group()):
        cut = broker.request_reach(auth)
        assert cut.principal == principal_of(auth)
    assert (alone.audience, alone.narrowed) == ("", False)
    assert (cut.audience, cut.narrowed) == ("group:g", True)
    assert cut.principal != alone.principal
    with reach.bound(reach.Reach(org=ORG)):
        own = broker.request_reach(auth)
        assert (own.principal, own.audience, own.narrowed) == (alone.principal, "", False)


def test_a_person_audience_names_the_handle_and_the_reading_person_narrows_nothing() -> None:
    """The reach names a person audience by login handle (`Audience.wire`), whichever
    spelling the request sent; an audience of the person read as is named, not narrowed."""
    auth = principal("viewer", subject="ana", org=ORG)
    sent = reach.Audience("user", name="ana", sent="user:ana@example.com")
    with reach.bound(reach.Reach(org=ORG, person="ana", audience=sent)):
        live = broker.request_reach(auth)
    assert (live.audience, live.narrowed) == ("user:ana", False)


async def test_a_namespace_outside_the_audience_reads_no_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        asked.append(namespace)
        return True

    async def reads(org: str, audience: Any) -> frozenset[str]:
        return frozenset({"team"})

    monkeypatch.setattr("server.auth.authz.row_reach", row_reach)
    monkeypatch.setattr(reach, "_namespaces", reads)
    with reach.bound(_group()):
        live = broker.request_reach(principal("viewer", subject="sa:reader", org=ORG))
        assert await live.admits("team") is True
        assert await live.admits("other") is False
    assert asked == ["team"]
