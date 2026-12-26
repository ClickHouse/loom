"""One chat call for bench readers and judges, on either provider.

The request is shaped the way Loom's own clients shape it: `server/llm/chat_completions.py`
and `server/llm/anthropic.py` build the payload, and `server/llm/traits.py` learns
each model's refused fields, lowest reasoning effort, output limit and the room
its hidden reasoning needs from the provider's answers; there is no model list here.
A chat-completions reply is read the way `LocalLLMClient` reads it, so a leading
`<think>` block is not the text. The HTTP call itself is the harness's: its
client (so tests can inject a transport) and its retry policy (this sends one
request per learned shape and raises on an HTTP error). Each billed reply is counted
into the harness's usage counter as it is read (`count_usage`), so a call that raises
after one, and a harness that retries it or gives up on it, still counts it.

A model named `claude*` goes to the Anthropic Messages API (ANTHROPIC_API_KEY);
every other name to an OpenAI-compatible endpoint (OPENAI_API_KEY,
`OPENAI_BASE_URL`). Each reply's usage is read into the OpenAI shape
(`prompt_tokens`, `completion_tokens`) for both providers. `price_name` gives the name
the price table lists a model under, for the harnesses that cap what they spend.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, NamedTuple

import httpx

from server.llm import anthropic as _anthropic
from server.llm import openai as _openai
from server.llm import traits
from server.llm.chat_completions import ChatCompletions
from server.observability.cost_accumulator import is_priced_for

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
# Model names a test or a dry run stands in with: grades from one are noise.
FAKE_JUDGE_PREFIXES = ("fake", "stub", "mock", "echo")


def is_claude(model: str) -> bool:
    return model.startswith("claude")


def require_real_judge(model: str) -> None:
    """Refuse a judged run whose judge is no model or a stand-in: its grades would be noise."""
    if not model or model.lower().startswith(FAKE_JUDGE_PREFIXES):
        raise SystemExit(f"judge model {model!r} is unknown or fake: no judged numbers")


def openai_chat_url() -> str:
    base = os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    return base.rstrip("/") + "/chat/completions"


def price_name(model: str) -> str:
    """`model` as the price table lists it, or "". A Gemini model is listed under its Vertex
    name, whose rate is not below the Gemini API's."""
    names = (model, f"vertex:{model}")
    return next((n for n in names if is_priced_for(n, embedding=False)), "")


# The most replies one `achat` call is billed for, each sent with at most the caller's cap
# plus `llm_hidden_reasoning_reserve_max`. A 400 bills nothing, and a 200 to a cut reply's
# re-send ends the call. So after the first billed reply (at least one send), each but
# the last takes at least two sends, a 400 that rebuilt the re-send and the reply to it,
# and the last at least one: n >= 2 replies take at least 2n - 2 of the
# `traits.MAX_RESENDS` + 1.
MAX_BILLED_REPLIES = (traits.MAX_RESENDS + 3) // 2  # not a setting: the send loop's bound


class _Reply(NamedTuple):
    """One reply as `achat` reads it, on either wire."""

    text: str
    usage: dict[str, int]  # OpenAI-shaped: prompt_tokens, completion_tokens
    hidden: int  # the reasoning tokens it reports
    starved: bool  # it hit its cap with no visible text
    reasoned: bool  # it showed reasoning, whatever its count


def count_usage(
    sink: dict[str, Any] | None, usage: Mapping[str, Any] | None, *, calls: int = 1
) -> None:
    """One billed reply's OpenAI-shaped usage block into a harness's `sink` (tin/tout/calls);
    a reply without a block still counts its call. The re-send of a reply starved by
    reasoning passes `calls=0`: its tokens belong to the call it re-sends."""
    if sink is None:
        return
    usage = usage or {}
    sink["tin"] = sink.get("tin", 0) + int(usage.get("prompt_tokens") or 0)
    sink["tout"] = sink.get("tout", 0) + int(usage.get("completion_tokens") or 0)
    sink["calls"] = sink.get("calls", 0) + calls


async def achat(
    client: httpx.AsyncClient,
    model: str,
    prompt: str,
    *,
    max_tokens: int,
    system: str = "",
    timeout_s: float = 120.0,
    api_key: str = "",
    json_object: bool = False,
    usage: dict[str, Any] | None = None,
) -> str:
    """One completion's text. `usage` is the harness's counter (tin/tout/calls, through
    `count_usage`): each billed reply is counted as it is read, before a re-send or a
    later error, and the call counts once, with the tokens of every billed reply when a
    reply starved by reasoning is re-sent with room.
    The re-sends follow `server.llm.traits` as the OpenAI client's do: a starved 400 and a
    cut reply are re-sent within the negotiation, so a 400 to either re-send that teaches
    a trait rebuilds the request at a first send's cap.
    `json_object` asks an OpenAI-compatible model for a JSON object; the Messages API
    has no such switch, so a Claude model is asked by the prompt alone.
    An HTTP error the model's traits do not explain raises `httpx.HTTPStatusError`."""
    if is_claude(model):
        key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        url = ANTHROPIC_URL
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}

        def build() -> dict[str, Any]:
            return _anthropic._payload(model, system, prompt, max_tokens, 0.0)

        def learn(resp: httpx.Response, sent: dict[str, Any]) -> bool:
            return _anthropic._refusal(model, resp, sent) is not None

        def resend(resp: httpx.Response, sent: dict[str, Any]) -> dict[str, Any] | None:
            return None  # the Messages API stops at the cap; it sends no starved 400

        def read(data: dict[str, Any]) -> _Reply:
            blocks = data.get("content") or []
            u = data.get("usage") or {}
            return _Reply(
                text="".join(b.get("text", "") for b in blocks if b.get("type") == "text"),
                usage={
                    "prompt_tokens": int(u.get("input_tokens") or 0),
                    "completion_tokens": int(u.get("output_tokens") or 0),
                },
                hidden=_anthropic._thinking_tokens(data),
                starved=_anthropic._thinking_starved(data),
                reasoned=_anthropic._thought(data),
            )

        def cap_field(sent: dict[str, Any]) -> str | None:
            return "max_tokens"
    else:
        key = api_key or os.environ.get("OPENAI_API_KEY", "")
        url = openai_chat_url()
        headers = {"Authorization": f"Bearer {key}"}

        wire = ChatCompletions()
        call = _openai.Call(
            system=system,
            user=prompt,
            max_tokens=max_tokens,
            response_format={"type": "json_object"} if json_object else None,
            temperature=0.0,
            effort="",
        )

        def build() -> dict[str, Any]:
            return wire.payload(model, call)

        def learn(resp: httpx.Response, sent: dict[str, Any]) -> bool:
            return _openai.learn_from_refusal(wire, model, resp, sent)

        def resend(resp: httpx.Response, sent: dict[str, Any]) -> dict[str, Any] | None:
            return _openai.resend_starved(wire, model, max_tokens, resp, sent)

        def read(data: dict[str, Any]) -> _Reply:
            reply = wire.reply(data)
            return _Reply(
                text=reply.text,
                usage={"prompt_tokens": reply.tokens_in, "completion_tokens": reply.tokens_out},
                hidden=reply.hidden,
                # The pinned function, not Reply.starved: a property cannot be pinned.
                starved=_openai.is_starved(reply.stop_reason, reply.text),
                reasoned=reply.reasoned,
            )

        def cap_field(sent: dict[str, Any]) -> str | None:
            return wire.cap_field(sent)

    calls = 1  # the call counts once, with its first billed reply

    def take(resp: httpx.Response) -> _Reply:
        """The reply of an answer that is no HTTP error, counted and noted as it is read."""
        nonlocal calls
        resp.raise_for_status()
        reply = read(resp.json())
        count_usage(usage, reply.usage, calls=calls)
        calls = 0
        traits.note_reply(model, reply.hidden, starved=reply.starved, reasoned=reply.reasoned)
        return reply

    payload = build()
    r = await client.post(url, headers=headers, json=payload, timeout=timeout_s)
    for _ in range(traits.MAX_RESENDS):
        if (again := resend(r, payload)) is not None:
            payload = again
        elif learn(r, payload):
            payload = build()
        else:
            reply = take(r)
            field = cap_field(payload)
            again = (
                traits.resend_payload(model, max_tokens, payload, field)
                if reply.starved and field
                else None
            )
            if again is None:
                return reply.text.strip()
            payload = again
        r = await client.post(url, headers=headers, json=payload, timeout=timeout_s)
    return take(r).text.strip()
