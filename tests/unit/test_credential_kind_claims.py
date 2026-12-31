"""Every token the server mints names its credential kind (the `ck` claim), which decides
the label rules its writes follow (`server.memory.domain.labels.writer_of`): each mint,
delegation and hand-built delegation in `server/` passes `credential_kind=` by name, and
the claim survives a round trip while an unknown kind reads as none."""

from __future__ import annotations

import ast
import dataclasses
import time
from pathlib import Path

import jwt as pyjwt
import pytest

from server.auth import keyring
from server.auth.jwt import mint_token, verify_token
from server.memory.app import run_reads
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
# The calls that make a token, by the name they are called under.
MINTERS = frozenset({"mint_token", "delegate", "Delegated"})
_SECRET = "root-secret-32-bytes-long-padding"


def _called(node: ast.Call) -> str:
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _missing() -> list[str]:
    out: list[str] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if not isinstance(node, ast.Call) or _called(node) not in MINTERS:
                continue
            # By name: a `**` splat could leave it out unseen.
            if not any(k.arg == "credential_kind" for k in node.keywords):
                out.append(f"{path.relative_to(ROOT)}:{node.lineno} {_called(node)}")
    return out


def test_every_mint_names_its_credential_kind() -> None:
    assert _missing() == [], (
        "a token minted without credential_kind= follows the label rules its other claims "
        "suggest; name its kind (server.core.principals.CREDENTIAL_KINDS)"
    )


@pytest.fixture(autouse=True)
def _signing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "jwt_secret", _SECRET)
    keyring._reset_for_tests()
    yield
    keyring._reset_for_tests()


@pytest.mark.parametrize("kind", ["person", "agent", "public_client", ""])
def test_the_kind_survives_a_round_trip(kind: str) -> None:
    token = mint_token(
        subject="sa:x", org="acme", namespaces=["c"], roles=["writer"], credential_kind=kind
    )
    assert ("ck" in pyjwt.decode(token, options={"verify_signature": False})) is bool(kind)
    assert verify_token(token).credential_kind == kind


def test_a_kind_no_build_knows_is_refused_at_mint_and_read_as_none() -> None:
    with pytest.raises(ValueError, match="not a credential kind"):
        mint_token(subject="sa:x", org="acme", namespaces=["c"], roles=[], credential_kind="x")
    now = int(time.time())
    claims = {
        "sub": "sa:x",
        "org": "acme",
        "namespaces": ["c"],
        "roles": [],
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "exp": now + 3600,
        "jti": "j1",
        "sa": True,
        "ck": "operator",
    }
    token = pyjwt.encode(claims, _SECRET, algorithm="HS256")
    assert verify_token(token).credential_kind == ""


@pytest.mark.parametrize(
    ("kind", "acting_for", "asker"),
    [
        ("person", "", "person"),
        ("", "", "person"),
        # A caller acting for a person follows the bot rules, whatever its token names.
        ("person", "sa:gateway", "registered_bot"),
        ("workload", "sa:gateway", "workload"),
    ],
)
def test_an_answer_token_names_the_kind_its_asker_writes_as(
    kind: str, acting_for: str, asker: str
) -> None:
    token = mint_token(
        subject="p1",
        org="acme",
        namespaces=["c"],
        roles=["writer"],
        is_service_account=False,
        credential_kind=kind,
    )
    auth = dataclasses.replace(verify_token(token), impersonated_by=acting_for)
    assert run_reads.credential_kind(auth) == asker
