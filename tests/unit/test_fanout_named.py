"""The fan-out of a search that names its namespaces: inside `named_scope` every fan-out
of its org is the named set, in its order, cut at each search's own cap, with no
directory read; outside the block, and for another org, nothing changes."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import fanout
from server.auth.fanout import Split, named_scope, namespaces_to_search, resolve_fanout

ORG = "acme"
NAMED = ("kb", "shared", "team", "ops")


@pytest.fixture
def directory_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The fan-out's directory reads, each recorded and answered with one namespace."""
    reads: list[str] = []

    class _Directory:
        async def fanout_namespaces(self, org: str, readable: Any, kinds: Any) -> list[str]:
            reads.append(org)
            return ["home", "mine"]

        async def public_namespaces(self, org: str, namespaces: Any) -> set[str]:
            return set()

    async def my_namespaces(org: str, subject: Any) -> list[str]:
        return ["home", "mine"]

    monkeypatch.setattr(fanout, "directory", lambda: _Directory())
    monkeypatch.setattr(fanout.context, "resolve_my_namespaces", my_namespaces)
    monkeypatch.setattr(fanout.context, "current_auth", lambda: None)
    monkeypatch.setattr(fanout, "auth_off_subject", lambda: "you")
    fanout.context.fanout_memo.set(None)
    return reads


async def test_a_search_of_its_own_namespace_reads_the_named_set(
    directory_reads: list[str],
) -> None:
    """Fails when a section that asks for its addressed namespace alone reads it instead
    of the named set, or the addressed namespace joins a set that leaves it out."""
    with named_scope(ORG, NAMED):
        assert await namespaces_to_search(ORG, "home", "this") == Split(list(NAMED), [])
        assert await namespaces_to_search(ORG, "home", "all_mine") == Split(list(NAMED), [])
    assert directory_reads == []


async def test_the_cap_cuts_the_set_in_its_order(directory_reads: list[str]) -> None:
    """Fails when a search reads more of the set than its cap and the first name, or
    cuts it in another order than the request's."""
    with named_scope(ORG, NAMED):
        assert await namespaces_to_search(ORG, "home", "all_mine", cap=1) == Split(
            ["kb", "shared"], ["team", "ops"]
        )
        knowledge = await resolve_fanout(ORG, 2, "collection")
    assert knowledge.split("home") == Split(["kb", "shared", "team"], ["ops"])


async def test_the_named_set_makes_no_directory_read(directory_reads: list[str]) -> None:
    """Fails when the named set's fan-out reads the caller's directory, which would cost
    a read and could widen the set."""

    class _Refusing:
        async def fanout_namespaces(self, *_args: Any) -> list[str]:
            raise AssertionError("the named set read the directory")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fanout, "directory", lambda: _Refusing())
        with named_scope(ORG, NAMED):
            assert (await resolve_fanout(ORG)).namespaces == NAMED


async def test_outside_the_block_and_for_another_org_the_fanout_is_unchanged(
    directory_reads: list[str],
) -> None:
    """Fails when the named set outlives its block, or reaches a fan-out of an org the
    request did not name it for."""
    with named_scope(ORG, NAMED):
        assert await namespaces_to_search("other", "home", "this") == Split(["home"], [])
        assert await namespaces_to_search("other", "home", "all_mine") == Split(
            ["home", "mine"], []
        )
    assert await namespaces_to_search(ORG, "home", "this") == Split(["home"], [])
    assert await namespaces_to_search(ORG, "home", "all_mine") == Split(["home", "mine"], [])
    assert directory_reads == ["other", ORG]


async def test_a_request_that_names_no_namespaces_leaves_the_fanout_as_it_is(
    directory_reads: list[str],
) -> None:
    """Fails when the block of a request that names no namespaces narrows or replaces
    its fan-out."""
    with named_scope(ORG, None):
        assert await namespaces_to_search(ORG, "home", "this") == Split(["home"], [])
        assert await namespaces_to_search(ORG, "home", "all_mine") == Split(["home", "mine"], [])
    assert directory_reads == [ORG]
