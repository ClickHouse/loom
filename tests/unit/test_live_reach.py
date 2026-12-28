"""A live reach answers from the caller's own principal set, reads each namespace's role
once, refuses what it cannot verify, and tells a namespace the request's audience alone cut
from one the caller cannot read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import authz, namespace_labels, working
from server.auth import reach as auth_reach
from server.live.app import broker
from server.live.app.reach import LiveReach
from server.operations.base import Role
from tests.unit.principals import principal


@pytest.fixture
def row_reach(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Role]]:
    """The role checks made, answering from `verdicts` (an exception raises)."""
    reads: list[tuple[str, Role]] = []
    verdicts: dict[tuple[str, Role], Any] = {
        ("team", Role.VIEWER): True,
        ("team", Role.WRITER): False,
        ("team", Role.ADMIN): None,
        ("broken", Role.VIEWER): RuntimeError("store"),
    }

    async def fake(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        reads.append((namespace, role))
        verdict = verdicts.get((namespace, role), False)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict

    monkeypatch.setattr("server.auth.authz.row_reach", fake)
    return reads


def _reach(**kw: Any) -> LiveReach:
    return LiveReach(org="acme", subject="alice@example.com", principal="p", **kw)


async def test_each_namespace_and_role_is_read_once(row_reach: list[tuple[str, Role]]) -> None:
    reach = _reach()
    assert await reach.admits("team") is True
    assert await reach.admits("team") is True
    assert await reach.admits("team", Role.WRITER) is False
    assert await reach.admits("other") is False
    assert row_reach == [("team", Role.VIEWER), ("team", Role.WRITER), ("other", Role.VIEWER)]


async def test_legs_that_ask_at_once_share_one_read(
    row_reach: list[tuple[str, Role]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each leg classified beside the others sends its own role check."""
    release = asyncio.Event()

    async def slow(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        row_reach.append((namespace, role))
        await release.wait()
        return True

    monkeypatch.setattr("server.auth.authz.row_reach", slow)
    reach = _reach()
    first, second = (asyncio.create_task(reach.admits("team")) for _ in range(2))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert row_reach == [("team", Role.VIEWER)]


async def test_a_cancelled_caller_leaves_the_read_to_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def slow(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        await release.wait()
        return True

    monkeypatch.setattr("server.auth.authz.row_reach", slow)
    reach = _reach()
    cut, kept = (asyncio.create_task(reach.admits("team")) for _ in range(2))
    await asyncio.sleep(0)
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    release.set()
    assert await kept is True


async def test_a_role_that_cannot_be_read_is_unverified(row_reach: list[tuple[str, Role]]) -> None:
    reach = _reach()
    assert await reach.admits("broken") is None
    assert await reach.admits("team", Role.ADMIN) is None
    assert await _reach(unreadable=True).admits("team") is None
    assert len(row_reach) == 2


async def test_an_audience_admits_by_role_or_subject(row_reach: list[tuple[str, Role]]) -> None:
    reach = _reach()
    assert await reach.audience_admits("team", ()) is True
    assert await reach.audience_admits("team", ("subject:alice@example.com",)) is True
    assert await reach.audience_admits("team", ("subject:bob@example.com",)) is False
    assert await reach.audience_admits("team", ("role:writer",)) is False
    assert await reach.audience_admits("team", ("role:writer", "subject:alice@example.com"))
    # A role that cannot be read leaves the answer unverified when no entry admits.
    assert await reach.audience_admits("team", ("role:admin",)) is None
    assert await reach.audience_admits("team", ("role:owner", "label:x")) is False


# The audience `group:g`, which reads `team` and `labelled` alone.
_GROUP = auth_reach.Reach(
    org="acme", audience=auth_reach.Audience("group", name="g", sent="group:g")
)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The gate (`authz.row_reach`) with its own audience step, by namespace: the caller
    reads all but `closed`; `work` is a bot's working namespace, admitted whatever the
    audience; the default label of `labelled` names a namespace the caller reads and
    `_GROUP` does not, and that of `hidden` one the caller does not read; `broken` raises.
    Returns the namespaces the gate was asked for."""
    asked: list[str] = []
    gate_reach = authz.row_reach

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        asked.append(namespace)
        return await gate_reach(org, namespace, role)

    async def working_admits(auth: Any, role: Role, org: str | None, namespace: str | None) -> bool:
        return namespace == "work"

    async def caller(
        auth: Any, role: Role, org: str | None, namespace: str | None, **kw: Any
    ) -> None:
        if namespace == "broken":
            raise RuntimeError("store")
        if namespace == "closed":
            raise PermissionError("missing")

    async def labels(auth: Any, org: str | None, namespace: str | None, role: Role) -> None:
        if namespace == "hidden":
            raise PermissionError("missing")
        if namespace == "labelled" and auth_reach.narrowed():
            auth_reach.note_withheld(namespace, namespace_labels.LabelWithheld.reason)
            raise namespace_labels.LabelWithheld("missing")

    async def reads(org: str, audience: Any) -> frozenset[str]:
        return frozenset({"team", "labelled"})

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(working, "working_admits", working_admits)
    monkeypatch.setattr(authz, "_check_caller", caller)
    monkeypatch.setattr(namespace_labels, "filter_reach", labels)
    monkeypatch.setattr(auth_reach, "_namespaces", reads)
    return asked


async def test_a_namespace_the_audience_alone_cut_is_told_from_one_the_caller_cannot_read(
    gate: list[str],
) -> None:
    """Fails when a namespace the caller reads and the audience does not (`ops`, `labelled`,
    `work`) is not told apart from one the caller cannot read (`closed`, and `hidden`, whose
    default label the gate decides after the audience) or whose check failed (`broken`),
    when one is not noted withheld under its reason, or when the cut is read more than once
    for a namespace."""
    with auth_reach.bound(_GROUP):
        reach = _reach(narrowed=True)
        assert await reach.cut_for_audience("team") is False
        for namespace in ("ops", "labelled", "work"):
            assert await reach.cut_for_audience(namespace) is True, namespace
            assert await reach.cut_for_audience(namespace) is True, namespace
        for namespace in ("closed", "hidden", "broken"):
            assert await reach.cut_for_audience(namespace) is False, namespace
        assert auth_reach.withheld_namespaces("audience") == {"ops", "work"}
        assert auth_reach.withheld_namespaces("labelled_namespace") == {"labelled"}
    # `admits` asks the gate for `team` and `labelled`, which the audience reads.
    assert sorted(gate) == [
        "broken",
        "closed",
        "hidden",
        "labelled",
        "labelled",
        "ops",
        "team",
        "work",
    ]


async def test_no_namespace_is_cut_for_an_audience_that_narrows_nothing(gate: list[str]) -> None:
    with auth_reach.bound(_GROUP):
        assert await _reach().cut_for_audience("ops") is False
        assert await _reach(narrowed=True, unreadable=True).cut_for_audience("ops") is False
    assert gate == []


def test_the_principal_is_the_one_principal_set_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker, "principal_of", lambda auth: "the-digest")
    auth = principal("viewer", org="acme", namespaces=("team",))
    reach = broker.request_reach(auth)
    assert (reach.org, reach.subject, reach.principal) == ("acme", auth.subject, "the-digest")
    assert not reach.unreadable


def test_a_token_that_cannot_be_read_gives_an_unreadable_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(auth: Any) -> str:
        raise ValueError("token")

    monkeypatch.setattr(broker, "principal_of", broken)
    reach = broker.request_reach(principal("viewer", org="acme", namespaces=("team",)))
    assert reach.unreadable and reach.principal == ""
    assert broker.request_reach(None).unreadable
