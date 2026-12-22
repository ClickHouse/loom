"""The namespaces a search names, each gated as a read: `readable_named` keeps the ones
the caller reads, in its order, and only counts the others, a name that does not exist
and one the caller may not read alike."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.errors import IdentityIncompleteError
from server.knowledge.app import readable

# What the stand-in grants let the caller read; any other name is refused, whether it
# exists or not.
READABLE = {"team", "kb", "shared", "personal-u"}


@pytest.fixture(autouse=True)
def _grants(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    checked: list[str] = []

    async def check_authorized(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        checked.append(namespace)
        if namespace == "unnamed":
            raise IdentityIncompleteError("the token names no namespace for this read")
        if namespace not in READABLE:
            raise PermissionError(f"no read on {namespace}")

    def personal_namespace(auth: Any, org: str, name: str) -> str:
        return "personal-u" if name == "@me" else name

    monkeypatch.setattr(readable.authz, "check_authorized", check_authorized)
    monkeypatch.setattr(readable, "personal_namespace", personal_namespace)
    return checked


async def test_the_readable_names_are_kept_and_the_others_counted() -> None:
    """Fails when an unreadable or unknown name is read, named, or counted apart from
    the other."""
    names = ["kb", "shared", "restricted", "no-such-namespace"]
    assert await readable.readable_named("acme", "team", names) == (["kb", "shared"], 2)


async def test_a_repeated_name_is_checked_and_counted_once(_grants: list[str]) -> None:
    """Fails when a name the request repeats, or `@me` beside its resolved form, is read
    or counted twice."""
    names = ["kb", "kb", "@me", "personal-u", "restricted", "restricted"]
    assert await readable.readable_named("acme", "team", names) == (["kb", "personal-u"], 1)
    assert _grants == ["kb", "personal-u", "restricted"]


async def test_an_alias_that_resolves_to_no_namespace_counts_as_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an `@me` the caller has no personal collection for refuses the call or
    goes uncounted."""

    def no_personal(auth: Any, org: str, name: str) -> str:
        if name == "@me":
            raise ValueError("'@me' names an end user's personal collection")
        return name

    monkeypatch.setattr(readable, "personal_namespace", no_personal)
    assert await readable.readable_named("acme", "team", ["@me", "kb", "@me"]) == (["kb"], 1)


async def test_the_addressed_namespace_is_read_only_when_listed(_grants: list[str]) -> None:
    """Fails when the namespace the transport gated joins a named set that leaves it out,
    or is checked again when the set lists it."""
    assert await readable.readable_named("acme", "team", ["kb"]) == (["kb"], 0)
    assert await readable.readable_named("acme", "team", ["kb", "team"]) == (["kb", "team"], 0)
    assert "team" not in _grants


async def test_an_incomplete_identity_for_one_name_counts_it_and_reads_the_rest() -> None:
    """Fails when a name whose check finds the identity incomplete refuses the whole
    search instead of counting as unread."""
    assert await readable.readable_named("acme", "team", ["unnamed", "kb"]) == (["kb"], 1)


async def test_the_names_are_checked_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the names are checked one after another, so a search naming many waits
    for the sum of their checks: each check here waits until every one has started."""
    names = ["kb", "shared", "restricted"]
    started: list[str] = []
    every_one = asyncio.Event()

    async def check_authorized(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        started.append(namespace)
        if len(started) == len(names):
            every_one.set()
        await asyncio.wait_for(every_one.wait(), timeout=1.0)
        if namespace not in READABLE:
            raise PermissionError(f"no read on {namespace}")

    monkeypatch.setattr(readable.authz, "check_authorized", check_authorized)
    assert await readable.readable_named("acme", "team", names) == (["kb", "shared"], 1)
