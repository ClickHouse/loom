"""An authorization response names the issuer the client was sent to (RFC 9207).

A present `iss` equals the issuer exactly, with no normalization, whether or not the
issuer's metadata advertises the parameter; an absent one passes only when the metadata
does not advertise it. Loom's sign-in broker judges its identity provider's callback by
the same rule, against the discovery document, which must name the issuer it was read
from.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from server.auth import oidc
from server.auth.issuer_check import advertises_response_issuer, response_issuer_ok
from server.settings import settings

_ISS = "https://idp.example.com"


@pytest.mark.parametrize(
    "iss, advertised, ok",
    [
        (_ISS, True, True),  # sent and advertised
        (None, False, True),  # neither sent nor advertised
        (None, True, False),  # advertised, then left out
        ("https://other.example.com", True, False),  # another issuer
        ("https://other.example.com", False, False),  # another issuer, never advertised
        (_ISS + "/", True, False),  # equal only once normalized
        ("HTTPS://IDP.EXAMPLE.COM", True, False),
        ("https://idp.example.com:443", True, False),
        ("", True, False),
    ],
    ids=[
        "supported",
        "not-advertised",
        "supported-missing",
        "wrong-issuer",
        "unexpected",
        "trailing-slash",
        "case",
        "default-port",
        "empty",
    ],
)
def test_an_authorization_response_names_its_issuer_exactly(
    iss: str | None, advertised: bool, ok: bool
) -> None:
    assert response_issuer_ok(iss, expected=_ISS, advertised=advertised) is ok


@pytest.mark.parametrize(
    "value, advertised",
    [(True, True), ("true", True), (1, True), (False, False), ("", False), (None, False)],
)
def test_metadata_advertises_the_parameter_by_any_truthy_value(
    value: Any, advertised: bool
) -> None:
    """The broker and the conformance client read the flag alike, failing closed."""
    flag = "authorization_response_iss_parameter_supported"
    metadata = {} if value is None else {flag: value}
    assert advertises_response_issuer(metadata) is advertised


@pytest.fixture
def discovery(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The identity provider's discovery document, served to the broker as it is when
    read."""
    monkeypatch.setattr(settings, "oidc_issuer", _ISS)
    oidc._discovery_cache.clear()
    doc: dict[str, Any] = {"issuer": _ISS, "jwks_uri": _ISS + "/keys"}
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=doc))
    real = httpx.AsyncClient
    monkeypatch.setattr(oidc.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    yield doc
    oidc._discovery_cache.clear()


@pytest.mark.parametrize(
    "iss, advertised, ok",
    [
        (_ISS, True, True),
        ("", False, True),
        ("", True, False),
        (_ISS + "/", False, False),
        ("https://other.example.com", False, False),
    ],
)
async def test_the_brokers_callback_follows_the_same_rule(
    discovery: dict[str, Any], iss: str, advertised: bool, ok: bool
) -> None:
    if advertised:
        discovery["authorization_response_iss_parameter_supported"] = True
    assert await oidc.check_callback_issuer(iss) is ok


async def test_a_discovery_document_naming_another_issuer_is_not_used(
    discovery: dict[str, Any],
) -> None:
    discovery["issuer"] = "https://other.example.com"
    with pytest.raises(ValueError, match="discovery issuer"):
        await oidc.check_callback_issuer("https://other.example.com")
    assert len(oidc._discovery_cache) == 0
