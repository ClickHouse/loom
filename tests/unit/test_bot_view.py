"""The one cut of a bot's per-namespace fields (`server/identity/app/bot_view.py`): a
platform admin reads a bot's registered roles as the registry holds them, anyone else the
roles its org-wide view reaches; with auth off nothing is cut, no caller with auth on is
refused, and a view that cannot be told refuses the page rather than answering part of
it. The statements that keep to a view take it in one form, its lists in order."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

import pytest

from server.auth import fail_closed, org_view
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.core import request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.principals import COLLECTION_PREFIX
from server.identity.app import bot_view
from server.operations.base import Role
from server.settings import settings

ROLES = [("triage", "writer"), ("vault", "viewer"), (f"{COLLECTION_PREFIX}research", "viewer")]
# `vault` is a restricted namespace hidden from the reader; it reads no collection.
VIEW = OrgWideView(hidden=frozenset({"vault"}), readable=frozenset())


def _auth(role: Role) -> AuthInfo:
    return AuthInfo(
        subject="lee@example.com",
        org="acme",
        namespaces=("*",),
        roles=(role,),
        is_service_account=False,
    )


def test_a_platform_admin_reads_every_registered_role_a_hidden_one_included() -> None:
    assert bot_view.roles_in_view(_auth(Role.PLATFORM_ADMIN), ROLES, VIEW) == ROLES


def test_an_org_admin_reads_only_the_roles_its_view_reaches() -> None:
    assert bot_view.roles_in_view(_auth(Role.ORG_ADMIN), ROLES, VIEW) == [("triage", "writer")]


def test_no_view_admits_every_namespace() -> None:
    assert all(bot_view.in_view(ns, None) for ns, _ in ROLES)
    assert bot_view.roles_in_view(None, ROLES, None) == ROLES


def test_a_view_admits_what_the_org_wide_view_admits() -> None:
    assert bot_view.in_view("triage", VIEW)
    assert not bot_view.in_view("vault", VIEW)
    assert not bot_view.in_view(f"{COLLECTION_PREFIX}research", VIEW)


def test_the_statements_take_the_view_in_one_form() -> None:
    view = OrgWideView(hidden=frozenset({"vault", "archive"}), readable=frozenset({"c:b", "c:a"}))
    hidden, scope, scope_params = bot_view.cut_of(view)
    assert hidden == ["archive", "vault"]
    assert "startsWith(namespace, {col_prefix:String})" in scope
    assert scope_params == {"col_prefix": COLLECTION_PREFIX, "col_readable": ["c:a", "c:b"]}
    every = OrgWideView(hidden=frozenset(), readable=None)
    assert bot_view.cut_of(every) == bot_view.cut_of(None) == ([], "", {})


async def test_the_view_is_the_org_wide_view_of_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[Any, str]] = []

    async def org_wide_view(auth: AuthInfo, org: str, **_: Any) -> OrgWideView:
        asked.append((auth, org))
        return VIEW

    monkeypatch.setattr(org_view, "org_wide_view", org_wide_view)
    caller = _auth(Role.ORG_ADMIN)
    assert await bot_view.view_for(caller, "acme") is VIEW
    assert asked == [(caller, "acme")]


async def _unasked(auth: AuthInfo, org: str, **_: Any) -> OrgWideView:
    raise AssertionError("a view read with no caller")


async def test_auth_off_reads_no_view(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_view, "org_wide_view", _unasked)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert await bot_view.view_for(None, "acme") is None


async def test_no_caller_with_auth_on_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_view, "org_wide_view", _unasked)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    with pytest.raises(AuthInsufficientError):
        await bot_view.view_for(None, "acme")


@pytest.mark.parametrize("cut", [False, True], ids=["none", "cut"])
async def test_a_view_that_cannot_be_told_refuses(
    monkeypatch: pytest.MonkeyPatch, cut: bool
) -> None:
    """Fails when a view a failed read cut (`cut`) is answered as whole rather than as a
    view of None (`none`). The caller is a platform admin, whose view reads no share and
    no repository gate: only a restricted namespace's grant read can cut it."""

    async def org_wide_view(auth: AuthInfo, org: str, **_: Any) -> OrgWideView | None:
        if not cut:
            return None
        fail_closed.note_unreadable()
        return VIEW

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(org_view, "org_wide_view", org_wide_view)
    with pytest.raises(BackendUnavailableError) as refused:
        await bot_view.view_for(_auth(Role.PLATFORM_ADMIN), "acme")
    assert refused.value.to_detail()["retryable"] is True
