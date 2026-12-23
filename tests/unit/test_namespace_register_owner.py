"""`namespace.register` writes the owner as the directory stores the person `owner_email`
names: an account's verified email as its login handle, so `admin.users` lists the person
once, and a handle or email a row is owned under or a grant is stored under as spelled
there. An owner who is nobody in the org is refused (422 `owner_unknown`) before anything is
written. No owner, the caller, the stored owner and any owner on a server that requires no
token are written as sent, with nothing read. The same calls on the deployment's stores,
under each memory authority, are `tests/integration/test_namespace_register_owner.py`'s."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.auth import aliases
from server.core.errors import ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as registry
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

pytestmark = pytest.mark.asyncio

# lee's account: an SSO sign-in, so its email is verified.
_LEE = {"owner_email": "lee", "contact_email": "lee@corp.example"}


class _Past(Exception):
    """The call passed the owner check: the next step was reached."""


@pytest.fixture
def register(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`namespace.register` by `ops` on a server that requires a token, up to the step
    after its owner check, which records the input it got. The directory holds lee's
    account; `kim` and `bob@corp.example`, who hold live grants and no account row; and
    `ann@corp.example`, who owns a row no account verifies the email of, as a person whose
    tokens carry their email does."""
    state: dict[str, Any] = {"existing": None, "sent": None, "reads": []}

    @asynccontextmanager
    async def held(*_: Any) -> Any:
        yield

    async def fetch_row(*_: Any, **__: Any) -> dict[str, Any] | None:
        return state["existing"]

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def past(input: NamespaceRegisterInput, *_: Any, **__: Any) -> None:
        state["sent"] = input
        raise _Past

    async def rows(org: str, subject: str, ch: Any, **_: Any) -> list[dict[str, Any]]:
        state["reads"].append(subject)
        return [dict(_LEE)] if subject.lower() in ("lee", _LEE["contact_email"]) else []

    async def account_handle(org: str, subject: str, **_: Any) -> str | None:
        state["reads"].append(subject)
        return {"lee": "lee", "ann@corp.example": "ann@corp.example"}.get(subject.lower())

    async def granted_spelling(org: str, subject: str, **_: Any) -> str | None:
        state["reads"].append(subject)
        return {"kim": "kim", "bob@corp.example": "bob@corp.example"}.get(subject.lower())

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(registry, "get_client", lambda: object())
    monkeypatch.setattr(registry, "resolve_subject", lambda *_: "ops")
    monkeypatch.setattr(registry, "account_change", held)
    monkeypatch.setattr(registry.namespaces_repo, "fetch_row", fetch_row)
    monkeypatch.setattr(registry, "refuse_taken_name", nothing)
    monkeypatch.setattr(registry, "require_admin_of_existing", nothing)
    monkeypatch.setattr(registry, "gate_row", nothing)
    monkeypatch.setattr(registry.attribution_settings, "plan", past)
    monkeypatch.setattr(aliases, "_rows_in_clickhouse", rows)
    monkeypatch.setattr(namespaces_repo, "account_handle", account_handle)
    monkeypatch.setattr(grants_repo, "granted_spelling", granted_spelling)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    return state


async def _owner_written(owner: str) -> None:
    with pytest.raises(_Past):
        await registry.handle_namespace_register(
            NamespaceRegisterInput(org="acme", namespace="launch", owner_email=owner)
        )


@pytest.mark.parametrize(
    ("sent", "written"),
    [
        ("Lee@Corp.example", "lee"),
        ("LEE", "lee"),
        ("lee", "lee"),
        ("kim", "kim"),
        ("BOB@corp.example", "bob@corp.example"),
        ("Ann@Corp.example", "ann@corp.example"),
    ],
)
async def test_an_owner_of_the_org_is_written_as_the_directory_stores_them(
    register: dict[str, Any], sent: str, written: str
) -> None:
    """Fails when an account's email is written as sent, which `admin.users` then lists as
    a second user beside the account's handle, or when a person whose tokens carry their
    email, with a grant or a row under it, is refused."""
    await _owner_written(sent)
    assert register["sent"].owner_email == written


async def test_an_accounts_email_with_an_old_row_under_it_is_written_as_its_handle(
    register: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row registered before this check may be owned under lee's email, a spelling
    `admin.users` lists beside lee. Fails when that row is looked up before the account,
    which writes the second spelling again."""

    async def with_old_row(org: str, subject: str, **_: Any) -> str | None:
        stored = {"lee": "lee", "lee@corp.example": "LEE@corp.example"}
        return stored.get(subject.lower())

    monkeypatch.setattr(namespaces_repo, "account_handle", with_old_row)
    await _owner_written("Lee@Corp.example")
    assert register["sent"].owner_email == "lee"


@pytest.mark.parametrize("owner", ["nobody@corp.example", "nobody"])
async def test_an_owner_who_is_nobody_in_the_org_is_refused(
    register: dict[str, Any], owner: str
) -> None:
    """Fails when the call writes a row whose owner is a user nobody signs in as."""
    with pytest.raises(ValidationError) as refused:
        await registry.handle_namespace_register(
            NamespaceRegisterInput(org="acme", namespace="launch", owner_email=owner)
        )
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["field"]) == ("owner_unknown", "owner_email")
    assert register["sent"] is None


async def test_an_email_unverified_for_its_account_is_refused(
    register: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An email counts only through an account that verified it, or through a row or grant
    stored under it: a password account's contact_email, which its owner typed, is
    neither."""

    async def verified_only(org: str, subject: str, ch: Any, **kw: Any) -> list[dict[str, Any]]:
        return [] if kw.get("verified", True) else [dict(_LEE)]

    monkeypatch.setattr(aliases, "_rows_in_clickhouse", verified_only)
    with pytest.raises(ValidationError) as refused:
        await registry.handle_namespace_register(
            NamespaceRegisterInput(
                org="acme", namespace="launch", owner_email=_LEE["contact_email"]
            )
        )
    assert refused.value.to_detail()["reason"] == "owner_unknown"


async def test_an_email_whose_account_signs_in_as_public_is_refused(
    register: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def public_account(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"owner_email": "public", "contact_email": "x@corp.example"}]

    monkeypatch.setattr(aliases, "_rows_in_clickhouse", public_account)
    with pytest.raises(ValidationError) as refused:
        await registry.handle_namespace_register(
            NamespaceRegisterInput(org="acme", namespace="launch", owner_email="x@corp.example")
        )
    assert refused.value.to_detail()["reason"] == "public_reserved"


@pytest.mark.parametrize(
    ("owner", "stored"),
    [("", None), ("ops", None), ("old@corp.example", "old@corp.example")],
)
async def test_no_owner_the_caller_and_the_stored_owner_are_written_as_sent(
    register: dict[str, Any], owner: str, stored: str | None
) -> None:
    """A row whose owner a writer typed before this check keeps it while its settings
    change: the stored owner sent back is not refused."""
    if stored is not None:
        register["existing"] = {"owner_email": stored, "active": True}
    await _owner_written(owner)
    assert register["sent"].owner_email == owner
    assert register["reads"] == []


async def test_a_server_that_requires_no_token_writes_any_owner_as_sent(
    register: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where no token is required (as Loom Lite runs by default) there are no accounts to
    name."""
    monkeypatch.setattr(settings, "auth_required", False)
    await _owner_written("ops@example.com")
    assert register["sent"].owner_email == "ops@example.com"
    assert register["reads"] == []
