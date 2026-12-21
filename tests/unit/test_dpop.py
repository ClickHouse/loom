"""DPoP proofs (RFC 9449) as `server.auth.dpop.verify_proof` checks them: the key's
thumbprint for a proof of each algorithm, and a refusal naming the check for every other."""

from __future__ import annotations

import base64
import json
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from jwt.algorithms import ECAlgorithm, OKPAlgorithm, RSAAlgorithm

from server.auth import dpop
from server.settings import settings

TARGET = "https://loom.example/v1/memory.search"
TARGETS = frozenset({TARGET})
NOW = 1_800_000_000.0
TOKEN = "header.payload.signature"


def _pair(alg: str) -> tuple[Any, dict[str, Any]]:
    if alg == "ES256":
        key: Any = ec.generate_private_key(ec.SECP256R1())
        return key, ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    if alg == "EdDSA":
        key = ed25519.Ed25519PrivateKey.generate()
        return key, OKPAlgorithm.to_jwk(key.public_key(), as_dict=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key, RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)


KEYS = {alg: _pair(alg) for alg in ("ES256", "EdDSA", "RS256")}
KEYS["PS256"] = KEYS["RS256"]


def _proof(
    alg: str = "ES256",
    *,
    header: dict[str, Any] | None = None,
    drop: tuple[str, ...] = (),
    signer: Any = None,
    **claims: Any,
) -> str:
    private, public = KEYS[alg]
    body = {"jti": "j-1", "htm": "POST", "htu": TARGET, "iat": int(NOW), **claims}
    for name in drop:
        body.pop(name)
    head = {"typ": "dpop+jwt", "jwk": public, **(header or {})}
    return pyjwt.encode(body, signer or private, algorithm=alg, headers=head)


def _part(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def _verify(proof: str, *, method: str = "POST", token: str | None = None) -> str:
    return dpop.verify_proof(proof, method=method, targets=TARGETS, access_token=token, now=NOW)


def _refused(proof: str, said: str, **kw: Any) -> None:
    with pytest.raises(dpop.ProofError, match=said):
        _verify(proof, **kw)


def test_the_thumbprint_is_rfc_7638s_example() -> None:
    n = (
        "0vx7agoebGcQSuuPiLJXZptN9nndrQmbXEps2aiAFbWhM78LhWx4cbbfAAtVT86zwu1RK7aPFFxuhDR1L6tSoc_"
        "BJECPebWKRXjBZCiFV4n3oknjhMstn64tZ_2W-5JsGY4Hc5n9yBXArwl93lqt7_RN5w6Cf0h4QyQ5v-65YGjQR0_"
        "FDW2QvzqY368QQMicAtaSqzs8KJZgnYb9c7d0zgdAZHzu6qMQvRL5hajrn1n91CbOpbISD08qNLyrdkt-bFTWhAI"
        "4vMQFh6WeZu0fM4lFd2NcRwr3XPksINHaQ-G_xBniIqbw0Ls1jF44-csFCur-kEgU8awapJzKnqDKgw"
    )
    jwk = {"kty": "RSA", "n": n, "e": "AQAB", "alg": "RS256", "kid": "2011-04-29"}
    assert dpop.thumbprint(jwk) == "NzbLsXh8uDCcd-6MNwXF4W_7noWXFZAfHkxZsRGC9Xs"


@pytest.mark.parametrize("alg", ["ES256", "EdDSA", "RS256", "PS256"])
def test_a_proof_of_each_algorithm_answers_its_keys_thumbprint(alg: str) -> None:
    assert _verify(_proof(alg)) == dpop.thumbprint(KEYS[alg][1])
    with_token = _proof(alg, ath=dpop.ath_of(TOKEN))
    assert _verify(with_token, token=TOKEN) == dpop.thumbprint(KEYS[alg][1])


def test_an_htu_with_a_query_and_fragment_matches_without_them() -> None:
    assert _verify(_proof(htu=f"{TARGET}?limit=5#top"))
    # Scheme and host case and the default port are not part of the comparison either.
    assert _verify(_proof(htu="HTTPS://Loom.Example:443/v1/memory.search"))


@pytest.mark.parametrize(
    ("header", "said"),
    [
        ({"typ": "JWT"}, "typ"),
        ({"jwk": {**KEYS["ES256"][1], "d": "c2VjcmV0"}}, "not a public key"),
        ({"jwk": "not-a-key"}, "not a public key"),
    ],
)
def test_a_header_off_its_shape_is_refused(header: dict[str, Any], said: str) -> None:
    _refused(_proof(header=header), said)


def test_alg_none_and_a_shared_secret_are_refused() -> None:
    body = {"jti": "j-1", "htm": "POST", "htu": TARGET, "iat": int(NOW)}
    head = {"typ": "dpop+jwt", "jwk": KEYS["ES256"][1]}
    _refused(pyjwt.encode(body, None, algorithm="none", headers=head), "alg")
    secret = pyjwt.encode(
        body, "s" * 32, algorithm="HS256", headers={**head, "jwk": {"kty": "oct"}}
    )
    _refused(secret, "alg")


@pytest.mark.filterwarnings("ignore::jwt.warnings.InsecureKeyLengthWarning")
def test_a_short_rsa_key_and_a_curve_its_alg_does_not_take_are_refused() -> None:
    short = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    jwk = RSAAlgorithm.to_jwk(short.public_key(), as_dict=True)
    _refused(_proof("RS256", header={"jwk": jwk}, signer=short), "fewer than 2048 bits")
    # Labelled ES256 though its key is P-384: refused before any signature is read.
    jwk = ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP384R1()).public_key(), as_dict=True)
    head = {"typ": "dpop+jwt", "alg": "ES256", "jwk": jwk}
    body = {"jti": "j-1", "htm": "POST", "htu": TARGET, "iat": int(NOW)}
    _refused(f"{_part(head)}.{_part(body)}.{_part('sig')}", "P-256")


def test_a_signature_by_another_key_is_refused() -> None:
    other = ec.generate_private_key(ec.SECP256R1())
    _refused(_proof(signer=other), "signature")


@pytest.mark.parametrize("claim", ["jti", "htm", "htu", "iat"])
def test_a_missing_claim_is_refused(claim: str) -> None:
    _refused(_proof(drop=(claim,)), "jti|htm|htu|iat")


def test_another_method_host_or_path_is_refused() -> None:
    _refused(_proof(), "for 'POST', not 'GET'", method="GET")
    _refused(_proof(htu="https://other.example/v1/memory.search"), "htu")
    _refused(_proof(htu="https://loom.example/v1/memory.set"), "htu")


def test_a_proof_older_than_the_window_or_from_the_future_is_refused() -> None:
    leeway = settings.jwt_leeway_seconds
    oldest = int(NOW) - dpop.PROOF_WINDOW_S - leeway
    assert _verify(_proof(iat=oldest))
    _refused(_proof(iat=oldest - 1), "older than 60 seconds")
    assert _verify(_proof(iat=int(NOW) + leeway))
    _refused(_proof(iat=int(NOW) + leeway + 1), "future")


def test_a_proof_for_another_token_is_refused() -> None:
    _refused(_proof(ath=dpop.ath_of("another.token.here")), "ath", token=TOKEN)
    _refused(_proof(), "ath", token=TOKEN)


def test_a_proof_past_its_size_bound_is_refused() -> None:
    padded = _proof(pad="x" * dpop.MAX_PROOF_BYTES)
    assert len(padded) > dpop.MAX_PROOF_BYTES
    _refused(padded, "at most 8192 bytes")
    _refused("x" * (dpop.MAX_PROOF_BYTES + 1), "at most 8192 bytes")
