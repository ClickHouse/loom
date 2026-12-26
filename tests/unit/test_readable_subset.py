"""The namespaces a read names, each gated as a read: `readable_subset` leaves out a name
the caller may not read, or whose check could not run, where `readable_namespaces`
refuses the call."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import fail_closed, namespace_labels
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, IdentityIncompleteError, ValidationError
from server.knowledge.app import readable
from server.operations.base import Role

READABLE = {"team", "ops", "personal-u"}


class _Unverified(PermissionError):
    unverified = True


@pytest.fixture(autouse=True)
def _grants(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    checked: list[str] = []

    async def check_authorized(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        checked.append(namespace)
        if namespace == "flaky":
            raise _Unverified("the grants could not be read")
        if namespace == "unnamed":
            raise IdentityIncompleteError("the token names no namespace for this read")
        if namespace not in READABLE:
            raise PermissionError(f"no read on {namespace}")

    def personal_namespace(auth: Any, org: str, name: str) -> str:
        return "personal-u" if name == "@me" else name

    monkeypatch.setattr(readable.authz, "check_authorized", check_authorized)
    monkeypatch.setattr(readable, "personal_namespace", personal_namespace)
    return checked


@pytest.mark.asyncio
async def test_a_readable_name_is_kept_and_the_others_left_out(_grants: list[str]) -> None:
    names = ["ops", "secret", "flaky", "@me"]
    assert await readable.readable_subset("o", "team", names) == ["team", "ops", "personal-u"]
    assert _grants == ["ops", "secret", "flaky", "personal-u"]


@pytest.mark.asyncio
async def test_repeats_and_the_calls_own_namespace_are_dropped(_grants: list[str]) -> None:
    out = await readable.readable_subset("o", "team", ["team", "ops", "ops", "@me", "@me"])
    assert out == ["team", "ops", "personal-u"]
    assert _grants == ["ops", "personal-u"], "one check per name"


@pytest.mark.asyncio
async def test_a_personal_alias_the_caller_has_none_of_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_personal(auth: Any, org: str, name: str) -> str:
        if name == "@me":
            raise ValueError("'@me' names an end user's personal collection")
        return name

    monkeypatch.setattr(readable, "personal_namespace", no_personal)
    assert await readable.readable_subset("o", "team", ["@me", "ops"]) == ["team", "ops"]


@pytest.mark.asyncio
async def test_readable_namespaces_still_refuses_the_first_unreadable_name() -> None:
    assert await readable.readable_namespaces("o", "team", ["ops"]) == ["team", "ops"]
    with pytest.raises(AuthInsufficientError, match="secret"):
        await readable.readable_namespaces("o", "team", ["ops", "secret", "flaky"])


def test_a_personal_alias_resolves_one_way_and_is_refused_dropped_or_kept_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller with no personal collection: a strict read refuses `@me`, a subset drops it
    and an answer set keeps it, to count it as left out."""

    def no_personal(auth: Any, org: str, name: str) -> str:
        if name == "@me":
            raise ValueError("'@me' names an end user's personal collection")
        return name

    monkeypatch.setattr(readable, "personal_namespace", no_personal)
    assert readable.resolve_alias(None, "o", "ops", otherwise="") == "ops"
    with pytest.raises(ValidationError, match="personal collection"):
        readable.resolve_alias(None, "o", "@me")
    assert readable.resolve_alias(None, "o", "@me", otherwise="") == ""
    assert readable.resolve_alias(None, "o", "@me", otherwise="@me") == "@me"


@pytest.mark.asyncio
async def test_a_name_whose_check_finds_the_identity_incomplete_is_left_out() -> None:
    assert await readable.readable_subset("o", "team", ["unnamed", "ops"]) == ["team", "ops"]


@pytest.mark.asyncio
async def test_readable_namespaces_still_raises_an_incomplete_identity() -> None:
    with pytest.raises(IdentityIncompleteError):
        await readable.readable_namespaces("o", "team", ["ops", "unnamed"])


@pytest.mark.asyncio
async def test_the_checks_run_side_by_side_within_their_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many names wait for a few checks, never more than the bound at once, and keep their
    order; a check that could not read what it needed leaves that noted for the caller,
    as a check run in line does."""
    names = [f"n{i}" for i in range(3 * fail_closed.NOTED_READS_AT_ONCE)]
    running = most = 0

    async def check_authorized(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        if namespace == "n3":
            fail_closed.note_unreadable()
            raise _Unverified("the grants could not be read")

    monkeypatch.setattr(readable.authz, "check_authorized", check_authorized)
    fail_closed.reset()
    out = await readable.readable_subset("o", "team", names)
    assert out == ["team", *(n for n in names if n != "n3")]
    assert most == fail_closed.NOTED_READS_AT_ONCE
    assert fail_closed.unreadable()


@pytest.mark.asyncio
async def test_the_checks_share_the_requests_memo_of_label_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each check runs in a task of its own, and every one needs the caller's read of one
    label namespace: it is read once for the request, by the checks that overlap it too,
    and kept for the checks after it."""
    caller = _caller()
    label_reads: list[str] = []

    async def claims_reach(auth: Any, org: str, namespace: str, *_: Any) -> bool:
        label_reads.append(namespace)
        await asyncio.sleep(0)  # the read yields, so the other checks start meanwhile
        return True

    async def check_authorized(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        assert await namespace_labels._caller_reads(auth, org, "hr")

    monkeypatch.setattr(readable.authz, "claims_reach", claims_reach)
    monkeypatch.setattr(readable.authz, "check_authorized", check_authorized)
    set_current_auth(caller)
    try:
        assert await readable.readable_subset("o", "team", ["ops", "eng", "sales"]) == [
            "team",
            "ops",
            "eng",
            "sales",
        ]
        assert await namespace_labels._caller_reads(caller, "o", "hr")
    finally:
        set_current_auth(None)
    assert label_reads == ["hr"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_fails", [False, True])
async def test_overlapping_checks_each_note_the_failed_reads_of_the_read_they_share(
    monkeypatch: pytest.MonkeyPatch, read_fails: bool
) -> None:
    """A read the shared label check needed that failed is noted for every check that
    awaits it, as its own read would be, and a failed read one check noted before it is
    noted for that check alone."""
    caller = _caller()
    label_reads: list[str] = []

    async def claims_reach(auth: Any, org: str, namespace: str, *_: Any) -> bool:
        label_reads.append(namespace)
        await asyncio.sleep(0)
        if read_fails:
            fail_closed.note_unreadable()
        return True

    async def check(noted_before: bool) -> tuple[bool | None, bool]:
        fail_closed.reset()
        if noted_before:
            fail_closed.note_unreadable()
        reads = await namespace_labels._caller_reads(caller, "o", "hr")
        return reads, fail_closed.unreadable()

    monkeypatch.setattr(readable.authz, "claims_reach", claims_reach)
    set_current_auth(caller)
    try:
        first, second = await asyncio.gather(check(True), check(False))
    finally:
        set_current_auth(None)
    assert label_reads == ["hr"]
    assert first == (True, True)
    assert second == (True, read_fails)


def _caller() -> AuthInfo:
    return AuthInfo(
        subject="alice", org="o", namespaces=("*",), roles=(Role.VIEWER,), is_service_account=False
    )
