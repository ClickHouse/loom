"""The gate's decision on a repository branch that takes its trunk's readers
(`authz._check_caller`, `authz.restricted_verdict`): a refused read of the branch is
decided again on the trunk, never a write, an admin op or a collection, and a refusal never
names the trunk."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.operations.base import Role

ORG, TRUNK, BRANCH = "acme", "code-api", "code-api-dev"


class _Directory:
    def __init__(self) -> None:
        self.trunks = {BRANCH: TRUNK}
        self.down = False
        self.asked: list[str] = []

    async def trunk_of(self, org: str, namespace: str) -> str:
        self.asked.append(namespace)
        if self.down:
            raise ClassificationUnavailable("the restricted set could not be read")
        return self.trunks.get(namespace, "")


class _Gate:
    """The per-namespace check: admits only `readable`, refusing in words that name the
    namespace, as the real one does."""

    def __init__(self, readable: set[str]) -> None:
        self.readable = readable
        self.checked: list[tuple[str, Any]] = []

    async def __call__(
        self, auth: Any, role: Role, org: str | None, namespace: str | None, **kw: Any
    ) -> None:
        self.checked.append((str(namespace), kw.get("known_grant")))
        if namespace not in self.readable:
            raise PermissionError(f"no {role.name.lower()} access to {org}/{namespace}")


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    found = _Directory()
    monkeypatch.setattr(authz, "directory", lambda: found)
    return found


def _gate(monkeypatch: pytest.MonkeyPatch, *readable: str) -> _Gate:
    gate = _Gate(set(readable))
    monkeypatch.setattr(authz, "_check_branch_claims", gate)
    return gate


def _auth() -> AuthInfo:
    return AuthInfo(
        subject="ada",
        org=ORG,
        namespaces=(TRUNK,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


async def test_a_refused_read_of_a_branch_is_decided_on_its_trunk(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    gate = _gate(monkeypatch, TRUNK)
    await authz._check_claims(_auth(), Role.VIEWER, ORG, BRANCH, known_grant=Role.VIEWER)
    # The branch's grant says nothing of the trunk: the trunk's is read again.
    assert gate.checked == [(BRANCH, Role.VIEWER), (TRUNK, authz._UNKNOWN_GRANT)]


async def test_an_admitted_read_of_a_branch_asks_no_trunk(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    _gate(monkeypatch, BRANCH)
    await authz._check_claims(_auth(), Role.VIEWER, ORG, BRANCH)
    assert directory.asked == []


@pytest.mark.parametrize("role", [Role.WRITER, Role.ADMIN], ids=["writer", "admin"])
async def test_a_write_or_an_admin_op_is_never_decided_on_the_trunk(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory, role: Role
) -> None:
    gate = _gate(monkeypatch, TRUNK)
    with pytest.raises(PermissionError, match=BRANCH):
        await authz._check_claims(_auth(), role, ORG, BRANCH)
    assert [ns for ns, _ in gate.checked] == [BRANCH] and directory.asked == []


async def test_a_collection_is_never_decided_on_a_trunk(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    collection = "shared:" + BRANCH
    directory.trunks[collection] = TRUNK
    monkeypatch.setattr(authz.sharing, "is_collection", lambda ns: ns == collection)
    _gate(monkeypatch, TRUNK)
    with pytest.raises(PermissionError):
        await authz._check_claims(_auth(), Role.VIEWER, ORG, collection)
    assert directory.asked == []


async def test_a_refusal_on_the_trunk_raises_the_branchs_own(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Its words never name the trunk, which the caller may not know exists."""
    _gate(monkeypatch)
    with pytest.raises(PermissionError) as refused:
        await authz._check_claims(_auth(), Role.VIEWER, ORG, BRANCH)
    assert str(refused.value) == f"no viewer access to {ORG}/{BRANCH}"
    assert refused.value.__cause__ is None and not getattr(refused.value, "unverified", False)


async def test_a_branch_that_takes_no_trunks_readers_refuses_as_it_did(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    directory.trunks = {}
    gate = _gate(monkeypatch, TRUNK)
    with pytest.raises(PermissionError, match=BRANCH):
        await authz._check_claims(_auth(), Role.VIEWER, ORG, BRANCH)
    assert [ns for ns, _ in gate.checked] == [BRANCH]


async def test_a_trunk_that_cannot_be_told_refuses_unverified(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    directory.down = True
    _gate(monkeypatch, TRUNK)
    with pytest.raises(PermissionError, match=BRANCH) as refused:
        await authz._check_claims(_auth(), Role.VIEWER, ORG, BRANCH)
    assert getattr(refused.value, "unverified", False)


async def test_the_restricted_verdict_of_a_branch_is_its_trunks(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    readable = {TRUNK}

    async def restricted(
        auth: Any, role: Role, org: str, namespace: str, grants: Any = None
    ) -> None:
        if namespace not in readable:
            raise PermissionError(f"{namespace} is restricted")

    monkeypatch.setattr(authz, "_check_restricted", restricted)
    assert await authz.restricted_verdict(_auth(), Role.VIEWER, ORG, BRANCH) is True
    assert await authz.restricted_verdict(_auth(), Role.WRITER, ORG, BRANCH) is False
    readable.clear()
    assert await authz.restricted_verdict(_auth(), Role.VIEWER, ORG, BRANCH) is False
    directory.trunks = {}
    assert await authz.restricted_verdict(_auth(), Role.VIEWER, ORG, BRANCH) is False
    directory.down = True
    assert await authz.restricted_verdict(_auth(), Role.VIEWER, ORG, BRANCH) is None


async def test_a_member_write_never_rests_on_the_trunks_readers(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """A token that names only the trunk reads a branch that takes the trunk's readers, but
    a grant on the branch makes its holder a member, who writes team rows there, only where
    the branch itself admits the token."""
    from server.code.app import member_writes

    async def grant(org: str, namespace: str, subject: str) -> Role:
        return Role.VIEWER

    gate = _gate(monkeypatch, TRUNK)
    monkeypatch.setattr(authz, "_is_code_namespace", lambda org, namespace: True)
    monkeypatch.setattr(authz, "_lookup_grant", grant)
    await authz.check_authorized(_auth(), Role.VIEWER, ORG, BRANCH)
    assert [ns for ns, _ in gate.checked] == [BRANCH, TRUNK]
    gate.checked.clear()
    assert not await member_writes.is_member(_auth(), ORG, BRANCH)
    assert [ns for ns, _ in gate.checked] == [BRANCH]
