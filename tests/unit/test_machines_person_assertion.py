"""A bot's person assertion (`machines.verify_person_assertion`): a JWT of its own key, of
header `typ` `loom-person+jwt`, that names the address of the person it asks to read as.
It is never a client assertion, and a client assertion is never one."""

from __future__ import annotations

import time
import uuid
from typing import Any

import jwt as pyjwt
import pytest

from server.auth import machines

ENDPOINT = "https://loom.example.com/oauth/token"


@pytest.fixture
def bot() -> tuple[dict[str, Any], bytes]:
    private, public = machines.generate_key()
    return {"name": "helpdesk", "org": "acme", "public_keys": machines.public_jwks(public)}, private


def _signed(
    key: bytes, *, typ: str = machines.PERSON_ASSERTION_TYP, life: int = 60, **over: Any
) -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    now = int(time.time())
    claims = {
        "iss": "helpdesk",
        "sub": "ada@example.com",
        "aud": ENDPOINT,
        "iat": now,
        "exp": now + life,
        "jti": uuid.uuid4().hex,
        **over,
    }
    headers = {"typ": typ} if typ else {}
    return pyjwt.encode(
        claims, load_pem_private_key(key, password=None), algorithm="ES256", headers=headers
    )


def test_a_person_assertion_names_the_address_in_lower_case(
    bot: tuple[dict[str, Any], bytes],
) -> None:
    m, key = bot
    proof = machines.verify_person_assertion(_signed(key, sub="Ada@Example.COM"), m, [ENDPOINT])
    assert proof.email == "ada@example.com" and len(proof.jti) == 32
    assert proof.exp > time.time()


@pytest.mark.parametrize(
    "over",
    [
        {"typ": ""},
        {"typ": "JWT"},
        {"iss": "other"},
        {"aud": "https://elsewhere.example.com/oauth/token"},
        {"life": 301},
        {"sub": "ada"},
        {"sub": "ada@x@example.com"},
        {"sub": "ada@"},
        {"sub": "ada @example.com"},
        {"sub": "a" * 310 + "@example.com"},
    ],
)
def test_an_assertion_that_is_not_the_bots_statement_of_one_address_is_refused(
    bot: tuple[dict[str, Any], bytes], over: dict[str, Any]
) -> None:
    m, key = bot
    with pytest.raises(machines.Refused) as e:
        machines.verify_person_assertion(_signed(key, **over), m, [ENDPOINT])
    assert e.value.error == "invalid_grant"


def test_another_bots_key_is_refused(bot: tuple[dict[str, Any], bytes]) -> None:
    m, _ = bot
    other, _ = machines.generate_key()
    with pytest.raises(machines.Refused) as e:
        machines.verify_person_assertion(_signed(other), m, [ENDPOINT])
    assert e.value.error == "invalid_grant"


def test_a_client_assertion_is_no_person_assertion(bot: tuple[dict[str, Any], bytes]) -> None:
    m, key = bot
    client = _signed(key, typ="", sub="helpdesk")
    with pytest.raises(machines.Refused) as e:
        machines.verify_person_assertion(client, m, [ENDPOINT])
    assert e.value.error == "invalid_grant"


async def test_a_person_assertion_is_no_client_assertion(
    bot: tuple[dict[str, Any], bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    m, key = bot

    async def get(name: str) -> dict[str, Any] | None:
        return m if name == "helpdesk" else None

    monkeypatch.setattr(machines, "get", get)
    with pytest.raises(machines.Refused) as e:
        await machines.verify_assertion(_signed(key), "helpdesk", [ENDPOINT])
    assert e.value.error == "invalid_client"
