"""`authz.delegated_role` is the highest role `authz._check_delegated` admits a delegated
token at, the role `code.repos`, `tracker.source.list` and `namespace.browse` report for
it. A `ceiling_bound` token (a strict bot acting for a person) reads code within its own
claim too, and a repository outside its reach answers as a missing one."""

from __future__ import annotations

from typing import Any

import pytest

import server.auth.authz as authz
from server.auth import delegation
from server.auth.jwt import AuthInfo
from server.core.grant_cache import GrantMap
from server.core.listed_names import quoted_name
from server.operations.base import Role, grant_rank

ORG, NS = "acme", "tracker-acme"


def _token(**kw: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": "sa:t",
        "org": ORG,
        "namespaces": ("*",),
        "roles": (Role.WRITER,),
        "is_service_account": True,
        "creator": "ann",
    }
    return AuthInfo(**{**base, **kw})


TOKENS = {
    "a list token naming it at viewer": _token(namespaces=(NS,), roles=(Role.VIEWER,)),
    "a list token naming another": _token(namespaces=("other",)),
    "a * token at writer": _token(),
    "a * admin token whose write claim leaves it out": _token(
        roles=(Role.ADMIN,), write_namespaces=("other",)
    ),
    "an ns_roles token at writer": _token(namespaces=(NS,), ns_roles=((NS, "writer"),)),
    "an ns_roles token naming another": _token(
        namespaces=("other",), ns_roles=(("other", "admin"),)
    ),
    "a ceiling-bound ns_roles token at viewer": _token(
        namespaces=(NS,), ns_roles=((NS, "viewer"),), ceiling_bound=True
    ),
    "a ceiling-bound ns_roles token naming another": _token(
        namespaces=("other",), ns_roles=(("other", "admin"),), ceiling_bound=True
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [False, True], ids=["tracker", "code"])
@pytest.mark.parametrize("token", list(TOKENS))
@pytest.mark.parametrize("creator", [None, Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_the_listed_role_is_the_highest_the_gate_admits(
    monkeypatch, token: str, creator: Role | None, code: bool
) -> None:
    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "may_be_restricted", _no)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _no)
    monkeypatch.setattr(authz, "_is_code_namespace", lambda _org, _ns: code)
    auth = TOKENS[token]
    admitted: Role | None = None
    for role in (Role.VIEWER, Role.WRITER, Role.ADMIN):
        try:
            await authz._check_delegated(auth, role, ORG, NS, creator)
        except PermissionError:
            continue
        admitted = role
    listed = authz.delegated_role(auth, ORG, NS, creator=creator, own=None, restricted=False)
    assert listed == admitted


RESTRICTED_TOKENS = {
    **TOKENS,
    "a list token naming it at admin": _token(namespaces=(NS,), roles=(Role.ADMIN,)),
    "a list token naming it whose write claim leaves it out": _token(
        namespaces=(NS,), write_namespaces=("other",)
    ),
    "a token of every org naming it": _token(org="*", namespaces=(NS,)),
}


class _Restricted:
    async def is_restricted(self, _org: str, _ns: str) -> bool:
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("serve", [True, False], ids=["served", "restricted serve off"])
@pytest.mark.parametrize("own", [None, Role.VIEWER, Role.WRITER, Role.ADMIN])
@pytest.mark.parametrize("token", list(RESTRICTED_TOKENS))
@pytest.mark.parametrize("creator", [None, Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_on_a_restricted_namespace_the_listed_role_is_the_highest_the_gate_admits(
    monkeypatch, token: str, creator: Role | None, own: Role | None, serve: bool
) -> None:
    """`_check_restricted` beside the creator's grant: a token of the namespace's org naming
    it, whose own role and own direct grant reach the role; none with restricted serving
    off."""
    monkeypatch.setattr(authz.settings, "restricted_serve", serve)

    async def _yes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "may_be_restricted", _yes)
    monkeypatch.setattr(authz, "directory", _Restricted)
    monkeypatch.setattr(authz, "_repository_read", lambda *_a: False)
    auth = RESTRICTED_TOKENS[token]
    grants = GrantMap(ranks={NS: grant_rank(own.name.lower()) if own else 0})
    admitted: Role | None = None
    for role in (Role.VIEWER, Role.WRITER, Role.ADMIN):
        try:
            await authz._check_delegated(auth, role, ORG, NS, creator, grants)
        except PermissionError:
            continue
        admitted = role
    listed = authz.delegated_role(auth, ORG, NS, creator=creator, own=own, restricted=True)
    assert listed == admitted


@pytest.mark.parametrize(
    "token",
    [
        _token(namespaces=(NS,), roles=(Role.ADMIN,)),
        _token(namespaces=(NS,), ns_roles=((NS, "admin"),)),
    ],
    ids=["flat", "ns_roles"],
)
def test_a_delegated_token_is_listed_at_writer_at_most_on_a_restricted_namespace(
    token: AuthInfo,
) -> None:
    """Fails when a listing shows a delegated admin token, whose creator and own subject
    both hold admin, as an admin of a restricted namespace, which the gate refuses
    (`authz.restricted_own_role`); off it the token is listed at admin."""
    held = {"creator": Role.ADMIN, "own": Role.ADMIN}
    assert authz.delegated_role(token, ORG, NS, **held, restricted=True) == Role.WRITER
    assert authz.delegated_role(token, ORG, NS, **held, restricted=False) == Role.ADMIN


def _code_entry(monkeypatch: pytest.MonkeyPatch, *, org_readable: bool) -> None:
    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    async def _readable(*_a: Any, **_k: Any) -> bool:
        return org_readable

    monkeypatch.setattr(authz, "may_be_restricted", _no)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _readable)
    monkeypatch.setattr(authz, "_is_code_namespace", lambda _org, _ns: True)
    monkeypatch.setattr(authz, "_access_hint", lambda *_a, **_k: " Join it with namespace.join.")


def _strict(ns: str, **kw: Any) -> AuthInfo:
    return _token(namespaces=(ns,), ns_roles=((ns, "viewer"),), **kw)


async def _refusal(auth: AuthInfo, creator: Role | None) -> str | None:
    try:
        await authz._check_delegated(auth, Role.VIEWER, ORG, NS, creator)
    except PermissionError as e:
        return str(e)
    return None


@pytest.mark.asyncio
async def test_a_ceiling_bound_token_reads_an_org_readable_repository_within_its_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a strict bot acting for a person reads an org-readable repository its own
    roles do not name, or is refused one they do: no grant is needed there."""
    _code_entry(monkeypatch, org_readable=True)
    assert await _refusal(_strict(NS, ceiling_bound=True), None) is None
    outside = await _refusal(_strict("other", ceiling_bound=True), None)
    assert outside == authz._denied_message(_strict("other"), ORG, NS)
    # A token that is not ceiling-bound reads it as anyone in the org does.
    assert await _refusal(_strict("other"), None) is None


@pytest.mark.asyncio
async def test_a_ceiling_bound_token_needs_the_creators_join_and_is_told_nothing_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a standard repository inside the ceiling is read without the person's
    join, or refused with a join hint, which tells it apart from a missing repository."""
    _code_entry(monkeypatch, org_readable=False)
    missing = authz._denied_message(_strict(NS), ORG, NS)
    assert await _refusal(_strict(NS, ceiling_bound=True), None) == missing
    assert await _refusal(_strict(NS, ceiling_bound=True), Role.VIEWER) is None
    assert await _refusal(_strict("other", ceiling_bound=True), Role.ADMIN) == missing
    # A token that is not ceiling-bound reads through the join alone, and is told to join.
    assert await _refusal(_strict("other"), Role.VIEWER) is None
    hinted = await _refusal(_strict(NS), None)
    assert hinted is not None and hinted.endswith("Join it with namespace.join.")


def test_a_ceiling_bound_listing_shows_no_role_outside_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(authz, "_is_code_namespace", lambda _org, _ns: True)
    for ceiling_bound, listed in ((True, None), (False, Role.VIEWER)):
        auth = _strict("other", ceiling_bound=ceiling_bound)
        assert (
            authz.delegated_role(auth, ORG, NS, creator=Role.WRITER, own=None, restricted=False)
            == listed
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["viewer", "writer"])
async def test_a_ceiling_bound_tokens_member_write_is_refused_as_a_missing_namespace(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Fails when a strict bot acting for a person with no grant on a repository is told
    to join it on a member's write where its roles name the repository at viewer: at
    writer the same write answers as a missing namespace."""
    _code_entry(monkeypatch, org_readable=False)
    auth = _token(subject="ann", namespaces=(NS,), ns_roles=((NS, role),), ceiling_bound=True)
    with pytest.raises(PermissionError) as refused:
        await authz._check_delegated(auth, Role.WRITER, ORG, NS, None, member_write=True)
    assert str(refused.value) == authz._denied_message(auth, ORG, NS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ceiling_bound", "named"),
    [(False, "the account that created this token"), (True, "the account this token acts for")],
)
async def test_a_refusal_names_the_account_a_ceiling_bound_token_acts_for(
    monkeypatch: pytest.MonkeyPatch, ceiling_bound: bool, named: str
) -> None:
    """Fails when a strict bot's call for a person, whose token that person did not create,
    is refused in words about the account that created its token."""

    async def _provisioned(*_a: Any) -> None:
        return None

    async def _inactive(*_a: Any) -> bool:
        return False

    _code_entry(monkeypatch, org_readable=False)
    monkeypatch.setattr(authz, "_check_provisioning", _provisioned)
    monkeypatch.setattr(delegation, "creator_account_active", _inactive)
    auth = _token(namespaces=(NS,), ns_roles=((NS, "writer"),), ceiling_bound=ceiling_bound)
    with pytest.raises(PermissionError) as below:
        await authz._check_delegated(auth, Role.WRITER, ORG, NS, Role.VIEWER)
    assert str(below.value).startswith(f"{named} holds VIEWER on ")
    with pytest.raises(PermissionError) as inactive:
        await authz._check_creator(auth, Role.WRITER, ORG, NS)
    assert str(inactive.value) == f"{named} is not active in {quoted_name(ORG)}"
