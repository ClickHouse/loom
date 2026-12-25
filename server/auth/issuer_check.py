"""The issuer check of an authorization response (RFC 9207). Pure: the sign-in broker
reads it, and so does the conformance suite's test client."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def advertises_response_issuer(metadata: Mapping[str, Any]) -> bool:
    """Whether an issuer's metadata advertises `authorization_response_iss_parameter_supported`,
    read as truthy: a value that is not a JSON boolean still obliges the response to name
    its issuer, so the check fails closed."""
    return bool(metadata.get("authorization_response_iss_parameter_supported"))


def response_issuer_ok(iss: str | None, *, expected: str, advertised: bool) -> bool:
    """Whether an authorization response's `iss` names the issuer the client was sent to.
    A present `iss` must equal `expected` exactly: no case folding, no default port, no
    trailing-slash or percent normalization. An absent `iss` passes only when the
    issuer's metadata does not advertise `authorization_response_iss_parameter_supported`.
    """
    if iss is None:
        return not advertised
    return iss == expected
