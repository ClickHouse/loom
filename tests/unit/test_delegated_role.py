"""`authz.delegated_role` is the highest role `authz._check_delegated` admits a delegated
token at, the role `code.repos` and `tracker.source.list` report for it."""

from __future__ import annotations

from typing import Any

import pytest

import server.auth.authz as authz
from server.auth.jwt import AuthInfo
from server.operations.base import Role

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
    listed = authz.delegated_role(
        auth, ORG, NS, creator=creator, own=None, restricted=False, code=code
    )
    assert listed == admitted


def test_a_restricted_namespace_needs_the_claim_to_name_it_and_an_own_grant() -> None:
    """`_check_restricted`: a token of the org naming the namespace, whose own role and
    own direct grant reach the role, beside the creator's grant."""
    naming = _token(namespaces=(NS,))

    def listed(auth: AuthInfo, own: Role | None) -> Role | None:
        return authz.delegated_role(
            auth, ORG, NS, creator=Role.ADMIN, own=own, restricted=True, code=True
        )

    assert listed(naming, Role.VIEWER) == Role.VIEWER
    assert listed(naming, Role.ADMIN) == Role.WRITER
    assert listed(naming, None) is None
    assert listed(_token(), Role.ADMIN) is None  # `*` never names a restricted namespace
