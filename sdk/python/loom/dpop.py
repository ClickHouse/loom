"""DPoP proofs (RFC 9449) for a bot whose token is bound to a key it holds.

`ProofKey.generate()` makes an ephemeral P-256 key, which never leaves this process's
memory; `proof(method, url, access_token)` signs one proof for one request. A server that
binds tokens answers the bot's token request with `token_type: DPoP`, and from then on
every request carries `Authorization: DPoP <token>` and a fresh proof (`loom.machine`).
Needs `pip install clickhouse-loom[machine]`.
"""

from __future__ import annotations

import base64
import hashlib
import time
import uuid
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from loom.errors import AuthInvalid


def proof_url(url: str) -> str:
    """`url` as a proof names it (`htu`): without its query and fragment."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", "", ""))


def ath_of(access_token: str) -> str:
    """The hash a proof sent with `access_token` carries: SHA-256, base64url."""
    digest = hashlib.sha256(access_token.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class ProofKey:
    """An ephemeral P-256 key that signs DPoP proofs."""

    def __init__(self, key: Any) -> None:
        from jwt.algorithms import ECAlgorithm

        self._key = key
        self._jwk = ECAlgorithm.to_jwk(key.public_key(), as_dict=True)

    @classmethod
    def generate(cls) -> ProofKey:
        try:
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError as e:
            raise AuthInvalid("DPoP needs `pip install clickhouse-loom[machine]`") from e
        return cls(ec.generate_private_key(ec.SECP256R1()))

    def proof(self, method: str, url: str, access_token: str | None = None) -> str:
        """A proof for one `method` request to `url`, carrying `access_token`'s hash
        when the request sends one."""
        import jwt

        claims: dict[str, Any] = {
            "jti": uuid.uuid4().hex,
            "htm": method.upper(),
            "htu": proof_url(url),
            "iat": int(time.time()),
        }
        if access_token is not None:
            claims["ath"] = ath_of(access_token)
        headers = {"typ": "dpop+jwt", "jwk": self._jwk}
        return jwt.encode(claims, self._key, algorithm="ES256", headers=headers)
