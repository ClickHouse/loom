"""The issuer check of an authorization response (RFC 9207). Pure: the sign-in broker
reads it, and so does the conformance suite's test client."""

from __future__ import annotations


def response_issuer_ok(iss: str | None, *, expected: str, advertised: bool) -> bool:
    """Whether an authorization response's `iss` names the issuer the client was sent to.
    A present `iss` must equal `expected` exactly: no case folding, no default port, no
    trailing-slash or percent normalization. An absent `iss` passes only when the
    issuer's metadata does not advertise `authorization_response_iss_parameter_supported`.
    """
    if iss is None:
        return not advertised
    return iss == expected
