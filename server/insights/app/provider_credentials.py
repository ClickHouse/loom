"""Encrypted operator configuration envelopes, never a public response shape."""

import json
from collections.abc import Mapping

from server.core.secrets_at_rest import configured, seal, unseal
from server.insights.api.models_provider_setup import ProviderSetupInput

_PURPOSE = "model-provider-configuration"
NO_SEALING_ROOT = "Set LOOM_SEALING_SECRET (at least 32 characters) before saving keys"


def seal_configuration(setup: ProviderSetupInput, existing_keys: Mapping[str, str]) -> str:
    """Keep omitted keys; an explicit replacement wins over the saved value."""
    if not configured():
        raise ValueError(NO_SEALING_ROOT)
    keys = dict(existing_keys)
    keys.update({provider: secret.get_secret_value() for provider, secret in setup.keys.items()})
    payload = {"format": 1, "setup": {**setup.model_dump(), "keys": keys}}
    return seal(_PURPOSE, json.dumps(payload, separators=(",", ":")))


def open_configuration(envelope: str) -> ProviderSetupInput:
    """Fail closed when a secret was rotated or the envelope is corrupt.

    Never fall back to fake providers or silently apply the environment after a
    saved configuration becomes unreadable. The operator must re-enter the keys.
    """
    plain = unseal(_PURPOSE, envelope)
    if not plain:
        raise ValueError("provider_configuration_unreadable")
    try:
        payload = json.loads(plain)
        if payload["format"] != 1:
            raise ValueError("unknown envelope version")
        return ProviderSetupInput.model_validate(payload["setup"])
    except (ValueError, KeyError, TypeError):
        # Pydantic's error structure can contain the submitted secret input.
        raise ValueError("provider_configuration_invalid") from None
