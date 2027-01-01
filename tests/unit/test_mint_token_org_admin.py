"""`loom mint-token --roles org_admin` mints the role only for a subject that already holds
a live org admin row in the token's org, so a deployment with no sign-in can hand an org
admin made with org.admin.add a token that acts as one. A token of `*` administers no org. A
deployment that keeps no org admin rows (Postgres with no router) mints it from the host for
any subject, audited in the org, as that mode's org-wide authority, and `loom org admin add`
names that command there."""

from __future__ import annotations

import asyncio
import functools
import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest

import server.cli as cli
from server.auth import authz
from server.cli import access
from server.cli import org as org_cli
from server.core import org_admins
from server.settings import settings

pytestmark = pytest.mark.usefixtures("stub_model_command")

_MINT = ["mint-token", "--subject", "oz@oth.test", "--namespaces", "*", "--json"]


class _NoKeys:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []


@pytest.fixture(autouse=True)
def _mint_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    async def is_admin(org: str, subject: str) -> bool:
        asked.append((org, subject))
        return (org, subject) == ("oth", "oz@oth.test")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "jwt_secret", "a-real-secret-that-is-not-the-default")
    monkeypatch.setattr(
        access, "run_connected", lambda run, **_declared: asyncio.run(run(_NoKeys()))
    )
    monkeypatch.setattr(org_admins, "kept", lambda: True)
    monkeypatch.setattr(org_admins, "is_admin", is_admin)
    return asked


def test_an_org_admin_gets_a_token_that_holds_the_role(
    capsys: pytest.CaptureFixture[str], _mint_offline: list[tuple[str, str]]
) -> None:
    assert cli.main([*_MINT, "--org", "oth", "--roles", "org_admin"]) == 0
    token = json.loads(capsys.readouterr().out)["token"]
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["roles"] == ["org_admin"] and claims["org"] == "oth"
    assert _mint_offline == [("oth", "oz@oth.test")]


@pytest.mark.parametrize(
    ("org", "code", "said"),
    [
        ("acme", 1, "oz@oth.test is not an org admin of acme: make them one first"),
        # Refused offline, as every other tenant role of `*` is.
        ("*", 2, "--org '*' mints only --platform-admin"),
    ],
)
def test_anyone_else_gets_no_token(
    capsys: pytest.CaptureFixture[str], org: str, code: int, said: str
) -> None:
    assert cli.main([*_MINT, "--org", org, "--roles", "org_admin", "writer"]) == code
    out, err = capsys.readouterr()
    assert out == "" and said in err


def test_a_deployment_that_keeps_no_org_admins_mints_one_audited(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _mint_offline: list[tuple[str, str]],
) -> None:
    """Fails when that mode, which keeps no org admin rows and whose platform_admin reaches
    no content, has no way to make an org admin, or mints one unaudited."""
    from server.observability import audit

    rows: list[tuple[str, dict[str, Any]]] = []

    async def emit(event: str, **kw: Any) -> str:
        rows.append((event, kw))
        return "row-hash"

    monkeypatch.setattr(org_admins, "kept", lambda: False)
    monkeypatch.setattr(audit, "emit", emit)
    assert cli.main([*_MINT, "--org", "acme", "--roles", "org_admin"]) == 0
    claims = pyjwt.decode(
        json.loads(capsys.readouterr().out)["token"], options={"verify_signature": False}
    )
    assert claims["roles"] == ["org_admin"] and claims["org"] == "acme"
    assert _mint_offline == []  # no row to read
    [(event, kw)] = rows
    assert (event, kw["org"], kw["subject"]["subject"]) == (
        "auth.org_admin_minted",
        "acme",
        "oz@oth.test",
    )


@pytest.mark.parametrize(
    ("kept", "said", "org", "subject"),
    [
        (False, functools.partial(org_cli._admin_add_refusal, False), "acme", "ann"),
        (False, authz.org_admin_how, "acme", "ann"),
        # Where rows are kept the mint needs the subject's row, which the gate's refusal
        # says to make first.
        (True, authz.org_admin_how, "oth", "oz@oth.test"),
    ],
    ids=["org-admin-add", "gate-no-rows", "gate-rows-kept"],
)
def test_the_mint_a_refusal_names_makes_the_org_admin(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kept: bool,
    said: Callable[[], str],
    org: str,
    subject: str,
) -> None:
    """Fails when the command `loom org admin add`, or the gate's refusal of an org's own op
    (`authz.org_admin_how`), prints does not parse, or does not mint the subject an
    org_admin token of the org."""
    from server.observability import audit

    async def emit(event: str, **kw: Any) -> str:
        return "row-hash"

    monkeypatch.setattr(org_admins, "kept", lambda: kept)
    monkeypatch.setattr(audit, "emit", emit)
    [printed] = re.findall(r"`(loom mint-token [^`]*)`", said())
    argv = shlex.split(printed.replace("<org>", org).replace("<subject>", subject))
    assert cli.main(argv[1:]) == 0
    claims = pyjwt.decode(capsys.readouterr().out.strip(), options={"verify_signature": False})
    assert (claims["org"], claims["sub"], claims["roles"]) == (org, subject, ["org_admin"])


def test_the_row_a_refusal_names_is_made_by_loom_org_admin_add(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `loom org admin add` that the gate's refusal (where rows are kept) or
    the mint's refusal of a subject with no row prints does not parse, or does not make
    that subject of that org an org admin. It is the way to an org's first org admin:
    org.admin.add and the Users page need one already."""
    made: list[tuple[str, str]] = []

    async def admin_add(args: Any) -> str:
        made.append((args.org, args.subject))
        return "made"

    monkeypatch.setattr(org_cli, "run_connected", lambda run, **_k: asyncio.run(run(None)))
    monkeypatch.setattr(org_cli, "_admin_add", admin_add)
    assert cli.main([*_MINT, "--org", "acme", "--roles", "org_admin"]) == 1
    for said, org, subject in (
        (authz.org_admin_how(), "oth", "oz@oth.test"),
        (capsys.readouterr().err, "acme", "oz@oth.test"),
    ):
        [printed] = re.findall(r"`(loom org admin add [^`]*)`", said)
        argv = shlex.split(printed.replace("<org>", org).replace("<subject>", subject))
        assert cli.main(argv[1:]) == 0
        assert made.pop() == (org, subject)


def test_an_unrecorded_host_mint_hands_out_no_token(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import audit

    async def lost(event: str, **kw: Any) -> str:
        return ""

    monkeypatch.setattr(org_admins, "kept", lambda: False)
    monkeypatch.setattr(audit, "emit", lost)
    assert cli.main([*_MINT, "--org", "acme", "--roles", "org_admin"]) == 1
    assert capsys.readouterr().out == ""


def test_the_other_roles_read_no_org_admin_row(
    capsys: pytest.CaptureFixture[str], _mint_offline: list[tuple[str, str]]
) -> None:
    assert cli.main([*_MINT, "--org", "oth", "--roles", "admin"]) == 0
    assert _mint_offline == []
