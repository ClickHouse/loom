"""Encrypted operator configuration envelopes, never a public response shape."""

import json
from collections.abc import Mapping

from server.core.secrets_at_rest import root_names, seal, unseal
from server.insights.api.models_provider_setup import ProviderSetupInput

_PURPOSE = "model-provider-configuration"


def seal_configuration(setup: ProviderSetupInput, existing_keys: Mapping[str, str]) -> str:
    """Keep omitted keys; an explicit replacement wins over the saved value. NoSealingRoot
    without a sealing root."""
    keys = dict(existing_keys)
    keys.update({provider: secret.get_secret_value() for provider, secret in setup.keys.items()})
    payload = {"format": 1, "setup": {**setup.model_dump(), "keys": keys}}
    return seal(_PURPOSE, json.dumps(payload, separators=(",", ":")))


def open_configuration(envelope: str, *, warn: bool = True) -> ProviderSetupInput:
    """Fail closed when a secret was rotated or the envelope is corrupt.

    Never fall back to fake providers or silently apply the environment after a
    saved configuration becomes unreadable. The operator must re-enter the keys.
    `warn=False` leaves the log line to a caller that reports the failure itself.
    """
    plain = unseal(_PURPOSE, envelope, warn=warn)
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


def unopened_refusal() -> str:
    """Why the saved model settings stay shut when `open_configuration` refuses them, and
    what opens them: only a sealing root does."""
    return (
        "Saved model settings do not open: set the sealing root that saved them as "
        f"{root_names()}, or run `loom secrets reseal` on the release that saved them"
    )
