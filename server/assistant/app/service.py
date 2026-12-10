"""Native assistant configuration and readiness; no durable runtime provisioning."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass

from server.assistant.domain.instructions import INSTRUCTIONS, INSTRUCTIONS_WITHOUT_SQL
from server.auth import keyring, revocation
from server.core import readiness
from server.core.provider_keys import provider_key
from server.llm import gateway
from server.llm.local import is_free_local_server
from server.observability import cost_accumulator
from server.observability.cost_accumulator import LOCAL_MODEL_PRICE
from server.settings import settings


@dataclass(frozen=True)
class Definition:
    provider: str
    model: str
    instructions: str = INSTRUCTIONS

    @property
    def price_model(self) -> str:
        if settings.assistant_price_model:
            return str(settings.assistant_price_model)
        if self.free:
            return LOCAL_MODEL_PRICE
        return cost_accumulator.named_price(self.provider, self.model)

    @property
    def free(self) -> bool:
        # A model on the operator's own server costs nothing, whatever its name; one
        # behind the inference gateway is billed and needs its price reference.
        return self.provider == "local" and is_free_local_server()


def current_definition() -> Definition:
    provider = settings.assistant_provider
    default_model = "fake-echo-1" if provider == "fake" else ""
    # Without a ClickHouse user per statement the model has no SQL tool (`Tools`).
    instructions = INSTRUCTIONS if settings.ch_users_per_statement() else INSTRUCTIONS_WITHOUT_SQL
    return Definition(provider, settings.assistant_model or default_model, instructions)


def configuration_error() -> str:
    if not settings.assistant_enabled:
        return "not_configured"
    definition = current_definition()
    if not definition.provider:
        return "provider_required"
    if not definition.model:
        return "model_required"
    if settings.assistant_answer_ceiling_usd <= 0:
        return "budget_required"
    if definition.provider == "local" and settings.off_gateway(settings.local_llm_base_url):
        # The send refuses a host the required gateway does not list (refuse_off_gateway),
        # and no price would change that, so this reason comes first.
        return "local_requires_gateway_host"
    if not cost_accumulator.is_priced_for(definition.price_model, embedding=False):
        return "model_price_unknown"
    # Exempt: the fake route, and the `local` entry itself on a free local server; a zero
    # reference the operator names (LOOM_ASSISTANT_PRICE_MODEL) is refused as anywhere.
    exempt = definition.provider == "fake" or (
        definition.free and definition.price_model == LOCAL_MODEL_PRICE
    )
    if not exempt and not any(cost_accumulator.PRICE_PER_1K_TOKENS[definition.price_model]):
        return "model_price_unknown"
    if definition.provider in ("anthropic", "openai"):
        if not provider_key(definition.provider) and not gateway.keyless():
            return "provider_key_missing"
    if definition.provider == "bedrock":
        if not settings.bedrock_region or importlib.util.find_spec("botocore") is None:
            return "bedrock_configuration_missing"
        if settings.gateway_required() or gateway.keyless():
            return "bedrock_requires_direct_route"
    if definition.provider == "vertex" and (settings.gateway_required() or gateway.keyless()):
        return "vertex_requires_direct_route"
    return _answer_token_error()


# The reasons `_answer_token_error` gives: the first clears once this process next reads
# loom.revoked_tokens from ClickHouse, the second once it reads loom.signing_keys.
TOKEN_STATE_REASONS = frozenset({"revocation_list_unready", "signing_keyring_unready"})


def _answer_token_error() -> str:
    """With auth off, why the revocation list or keyring an answer token is checked
    against would refuse it, so the answer is refused before the model is paid; '' with
    auth on, where the required readiness checks report that state."""
    if settings.auth_actually_required():
        return ""
    if not revocation.token_state_fresh(revocation.loaded(), revocation.snapshot_age_seconds()):
        return "revocation_list_unready"
    if not revocation.token_state_fresh(keyring.loaded(), keyring.snapshot_age_seconds()):
        return "signing_keyring_unready"
    return ""


def assistant_state() -> tuple[bool | None, str]:
    if not settings.assistant_enabled:
        return None, ""
    error = configuration_error()
    return not error, error


def readiness_check() -> readiness.CheckResult:
    error = configuration_error()
    return readiness.result(not error, error)
