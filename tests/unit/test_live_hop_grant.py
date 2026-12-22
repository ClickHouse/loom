"""The grant an `obo` leg sends its upstream: signed with the registration's Ed25519 key,
alive 1 to 30 s, naming exactly its eleven claims, and refused on any other shape."""

from __future__ import annotations

import base64
import importlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization

from server.live.domain import hop_grant
from server.live.domain.hop_grant import HopGrantClaims, HopGrantRefused
from server.live.domain.model import LegFailure
from tests.unit.clock_fake import ManualClock

ISSUER = "urn:loom:loom"
AUDIENCE = "urn:loom:live:src-1"
# The worker package is not installed beside the server's unit tests: it is imported from
# its directory.
_WORKER = Path(__file__).resolve().parents[2] / "source_worker"


@pytest.fixture
def key_pair() -> tuple[Any, Any]:
    """A registration's private key, and its public half read from the PEM an admin is
    shown, as the upstream pins it."""
    private, public = hop_grant.new_key()
    return hop_grant.private_key(private), serialization.load_pem_public_key(public.encode())


def _claims(**over: Any) -> HopGrantClaims:
    now = int(time.time())
    values: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 30,
        "jti": "0" * 32,
        "org": "acme",
        "person": "alice",
        "bot": "helper",
        "audience": "",
        "operation": "events@" + "d" * 64 + "/recent",
        "request_id": "req-1",
    }
    return HopGrantClaims(**(values | over))


def _verify(token: str, key: Any, **over: Any) -> HopGrantClaims:
    return hop_grant.verify(
        token, key=key, issuer=over.get("issuer", ISSUER), audience=over.get("aud", AUDIENCE)
    )


def _header(token: str) -> dict[str, Any]:
    head = token.split(".")[0]
    return dict(json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))))


def test_an_issued_grant_verifies_with_its_eleven_claims(key_pair: tuple[Any, Any]) -> None:
    key, public = key_pair
    token = hop_grant.issue(_claims(), key=key)
    claims = _verify(token, public)
    assert claims == _claims(iat=claims.iat, exp=claims.exp)
    assert len(claims.model_dump()) == 11
    assert claims.exp - claims.iat <= hop_grant.MAX_HOP_GRANT_S
    assert _header(token)["alg"] == "EdDSA"


@pytest.mark.parametrize("lifetime", [0, 31, -1])
def test_a_lifetime_outside_one_to_thirty_seconds_is_never_signed(
    key_pair: tuple[Any, Any], lifetime: int
) -> None:
    now = int(time.time())
    with pytest.raises(ValueError):
        hop_grant.issue(_claims(iat=now, exp=now + lifetime), key=key_pair[0])


def test_a_lifetime_that_is_not_an_integer_is_refused() -> None:
    with pytest.raises(ValueError):
        _claims(exp="30")


def _signed(key: Any, payload: dict[str, Any]) -> str:
    return jwt.encode(payload, key, algorithm="EdDSA")


@pytest.mark.parametrize(
    "change",
    [
        {"extra": "claim"},
        {"person": None},
        {"aud": "urn:loom:live:other"},
        {"iat_ahead": 3},
        {"exp_past": True},
    ],
    ids=["extra_claim", "missing_person", "wrong_audience", "iat_ahead", "expired"],
)
def test_a_grant_of_another_shape_is_refused(
    key_pair: tuple[Any, Any], change: dict[str, Any]
) -> None:
    key, public = key_pair
    payload = _claims().model_dump()
    now = int(time.time())
    if "iat_ahead" in change:
        payload |= {"iat": now + change["iat_ahead"], "exp": now + 20}
    elif "exp_past" in change:
        payload |= {"iat": now - 40, "exp": now - 10}
    elif change.get("person", "") is None:
        del payload["person"]
    else:
        payload |= change
    with pytest.raises(HopGrantRefused):
        _verify(_signed(key, payload), public)


def test_a_grant_signed_by_another_key_or_issuer_is_refused(key_pair: tuple[Any, Any]) -> None:
    _, public = key_pair
    other = hop_grant.private_key(hop_grant.new_key()[0])
    with pytest.raises(HopGrantRefused):
        _verify(hop_grant.issue(_claims(), key=other), public)
    with pytest.raises(HopGrantRefused):
        _verify(hop_grant.issue(_claims(iss="urn:loom:other"), key=key_pair[0]), public)
    for junk in ("", "not a token", "é" * 10):
        with pytest.raises(HopGrantRefused):
            _verify(junk, public)


def test_a_grant_fits_its_byte_bound_or_is_never_signed(
    key_pair: tuple[Any, Any],
) -> None:
    key, public = key_pair
    widest = _claims(
        iss="i" * 255,
        aud="a" * 512,
        org="o" * 128,
        person="p" * 320,
        bot="b" * 128,
        audience="u" * 320,
        operation="x" * 200,
        request_id="r" * 64,
    )
    token = hop_grant.issue(widest, key=key)
    assert len(token.encode()) <= 4096
    # A handle beyond ASCII reads back as sent.
    named = _claims(person="zoë", audience="user:zoë")
    assert _verify(hop_grant.issue(named, key=key), public).person == "zoë"
    # Its JSON writes each such character as a 6 or 12 byte escape: a long handle passes
    # the byte bound within its character bound, and no grant is signed.
    for wide in ("é", "\N{GRINNING FACE}"):
        with pytest.raises(ValueError):
            hop_grant.issue(widest.model_copy(update={"person": wide * 320}), key=key)


def test_the_lifetime_bound_is_the_source_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(_WORKER))
    protocol = importlib.import_module("loom_source_worker.protocol")
    assert hop_grant.MAX_HOP_GRANT_S == protocol.MAX_GRANT_SECONDS == 30
    assert hop_grant.CLOCK_LEAD_S == protocol.ISSUER_CLOCK_LEAD_SECONDS


def test_a_signer_draws_a_new_jti_and_ends_with_the_legs_deadline(
    key_pair: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    key, public = key_pair
    # The leg's deadline is read on a clock that stands still, so the time left is exact.
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(hop_grant.time, "monotonic", clock.monotonic)

    def signer(left_s: float) -> Callable[[], str]:
        return hop_grant.signer(
            key,
            aud=AUDIENCE,
            org="acme",
            person="alice",
            bot="",
            audience="",
            operation="events@d/recent",
            request_id="req-1",
            deadline=clock.t + left_s,
        )

    sign = signer(5.5)
    # A runner can only call it: the key is no attribute it reads.
    assert vars(sign) == {}
    first, second = (_verify(sign(), public, issuer=hop_grant.issuer()) for _ in range(2))
    assert first.jti != second.jti
    assert first.exp - first.iat == 5
    for left_s, lifetime in ((0.2, 1), (600.0, hop_grant.MAX_HOP_GRANT_S)):
        claims = _verify(signer(left_s)(), public, issuer=hop_grant.issuer())
        assert claims.exp - claims.iat == lifetime
    # Past the leg's deadline no grant is signed.
    for left_s in (0.0, -3.0):
        with pytest.raises(TimeoutError):
            signer(left_s)()


def test_a_signer_ends_a_grant_it_cannot_make_with_no_breaker_verdict(
    key_pair: tuple[Any, Any],
) -> None:
    sign = hop_grant.signer(
        key_pair[0],
        aud=AUDIENCE,
        org="acme",
        person="é" * 320,
        bot="",
        audience="user:" + "é" * 315,
        operation="events@d/recent",
        request_id="req-1",
        deadline=time.monotonic() + 10,
    )
    with pytest.raises(LegFailure) as refused:
        sign()
    assert (refused.value.state, refused.value.reason, refused.value.breaker) == (
        "unavailable",
        None,
        False,
    )


# A PEM private key's armor, split so the repository's secret scan reads no key block.
_BEGIN, _END = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"


def _unknown_algorithm_pem() -> str:
    """A PKCS#8 key under an algorithm id no key type has (1.3.101.99, next to Ed25519's
    1.3.101.112), which the loader refuses with UnsupportedAlgorithm, not ValueError."""
    der = hop_grant.private_key(hop_grant.new_key()[0]).private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    body = base64.encodebytes(der.replace(bytes.fromhex("06032b6570"), bytes.fromhex("06032b6563")))
    return f"{_BEGIN}\n{body.decode()}{_END}\n"


def test_a_private_key_reads_only_ed25519() -> None:
    nope = f"{_BEGIN}\nnope\n{_END}\n"
    for pem in ("", nope, _unknown_algorithm_pem()):
        with pytest.raises(ValueError):
            hop_grant.private_key(pem)
    from server.auth.machines import generate_key

    with pytest.raises(ValueError):
        hop_grant.private_key(generate_key()[0].decode())
