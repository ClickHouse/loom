"""A chat-completions server the operator runs (Ollama, llama.cpp's server, vLLM).

The request and reply are OpenAI's chat-completions shape, so this is the OpenAI client
speaking chat completions to `LOOM_LOCAL_LLM_BASE_URL`, sending no key. Off the inference
gateway its calls cost nothing in the cost ledger, priced as `local` whatever the model;
behind it they are the served model's, which a gateway may bill.
"""

from __future__ import annotations

import httpx

from server.llm import gateway
from server.llm.chat_completions import ChatCompletions
from server.llm.openai import OpenAILLMClient, Wire
from server.observability.cost_accumulator import LOCAL_MODEL_PRICE
from server.settings import settings
from server.settings.catalog import url_host


def is_free_local_server() -> bool:
    """Whether a `local` call goes to a server the operator runs for nothing: Loom sends
    it no credential (no workload token, no userinfo in LOOM_LOCAL_LLM_BASE_URL, which
    httpx would send as Basic auth), names no customer for a gateway to meter by
    (LOOM_INFERENCE_CUSTOMER_HEADER), and LOOM_INFERENCE_GATEWAY_HOSTS does not list its
    host. A Chat-Completions-only gateway reached through `local` bills per token. A
    credential added outside Loom (mesh mTLS, an egress proxy that injects a key) is the
    operator's to declare, with LOOM_ASSISTANT_PRICE_MODEL."""
    try:
        url = httpx.URL(settings.local_llm_base_url)
    except httpx.InvalidURL:
        return False
    return (
        not gateway.keyless()
        and not url.userinfo
        and not settings.inference_customer_header
        and url_host(settings.local_llm_base_url) not in settings.gateway_hosts()
    )


def is_free_local_request(url: httpx.URL) -> bool:
    """Whether a request to `url` goes to the free local server: its scheme, host and port
    are LOOM_LOCAL_LLM_BASE_URL's while `is_free_local_server` holds. Keyed on where it
    goes, never on the model its body names."""
    if not is_free_local_server():
        return False
    base = httpx.URL(settings.local_llm_base_url)
    return (url.scheme, url_host(str(url)), url.port) == (
        base.scheme,
        url_host(settings.local_llm_base_url),
        base.port,
    )


class LocalLLMClient(OpenAILLMClient):
    provider = "local"
    _source = "local:chat"
    # Ollama ignores max_completion_tokens without refusing it, so the cap goes as
    # max_tokens, which every chat-completions server reads.
    _wire: Wire = ChatCompletions(cap_name="max_tokens")
    _needs_key = False

    @property
    def _price_model(self) -> str:
        return LOCAL_MODEL_PRICE if is_free_local_server() else super()._price_model

    def _root(self) -> str:
        return settings.local_llm_base_url

    async def _headers(self, url: str) -> dict[str, str]:
        # No key of its own: behind an inference gateway the workload's token, which
        # also refuses a host off the gateway; otherwise no bearer at all.
        bearer = await gateway.bearer("", url)
        return {"Authorization": f"Bearer {bearer}"} if bearer else {}
