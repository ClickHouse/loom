"""`auth_security_event_transmitters_json`: each transmitter names an https keys URL, its
audience and the orgs it reaches by name, and is never also a token issuer."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from pydantic import ValidationError

from server.settings import Transmitter
from server.settings.catalog import AuthSettings

SPEC = {"jwks_url": "https://idp.example.com/keys", "audience": "loom", "orgs": ["acme"]}


def _settings(raw: object, **other: Any) -> AuthSettings:
    return AuthSettings(auth_security_event_transmitters_json=json.dumps(raw), **other)


def test_a_transmitter_is_read_by_its_issuer() -> None:
    raw = {"https://idp.example.com": {**SPEC, "orgs": ["acme", " globex "]}}
    assert _settings(raw).security_event_transmitters() == {
        "https://idp.example.com": Transmitter(
            jwks_url=SPEC["jwks_url"], audience="loom", orgs=("acme", "globex")
        )
    }
    # Base64 JSON, as every JSON setting takes, reads the same.
    encoded = base64.b64encode(json.dumps(raw).encode()).decode()
    assert (
        AuthSettings(auth_security_event_transmitters_json=encoded).security_event_transmitters()
        == _settings(raw).security_event_transmitters()
    )


def test_unset_there_is_no_transmitter() -> None:
    assert AuthSettings().security_event_transmitters() == {}


@pytest.mark.parametrize(
    ("spec", "said"),
    [
        ("not-an-object", "expected"),
        ({**SPEC, "roles": ["admin"]}, "unknown fields"),
        ({**SPEC, "jwks_url": "http://idp.example.com/keys"}, "https URL"),
        ({**SPEC, "audience": ""}, "audience"),
        ({**SPEC, "audience": "a" * 257}, "audience"),
        ({**SPEC, "orgs": []}, "orgs"),
        ({**SPEC, "orgs": "acme"}, "orgs"),
        ({**SPEC, "orgs": [" "]}, "orgs"),
        ({**SPEC, "orgs": ["acme", "ac*"]}, "no `\\*`"),
    ],
)
def test_a_transmitter_off_its_shape_is_refused(spec: object, said: str) -> None:
    with pytest.raises(ValidationError, match=said):
        _settings({"https://idp.example.com": spec})


def test_the_setting_maps_issuers_to_transmitters() -> None:
    listed = base64.b64encode(json.dumps([SPEC]).encode()).decode()
    with pytest.raises(ValidationError, match="must map issuer"):
        AuthSettings(auth_security_event_transmitters_json=listed)


def test_a_transmitter_is_never_a_token_issuer() -> None:
    with pytest.raises(ValidationError, match="both security event transmitters and token"):
        _settings({"idp": SPEC}, jwt_trusted_issuers="idp")
    end_user = {"idp": {"orgs": ["acme"], "keys": {"k": "pem"}}}
    with pytest.raises(ValidationError, match="both security event transmitters and token"):
        _settings({"idp": SPEC}, jwt_end_user_issuers_json=json.dumps(end_user))
