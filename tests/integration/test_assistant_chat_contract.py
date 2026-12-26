"""The chat route's answers hold to its pinned contract against a live server: a whole
answer validates against `ChatCompletionAnswer`, which refuses a key it does not declare,
and each pinned event of a streamed answer validates against its model, in the order the
route's snapshot gives (`tests/unit/snapshots/assistant_contract.json`).

The answers run only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states that the server's
assistant answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
`test_assistant_options.py` runs.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.assistant.api.models_chat import CHAT_EVENTS, ChatCompletionAnswer
from tests.integration._eventually import acl_change_adopted_async
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

ROUTE = "/v1/assistant/chat/completions"
OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# Longer than the longest an answer may run: the assistant refuses a token that would
# expire before its answer could.
TOKEN_TTL_S = 2 * 3600
SNAPSHOT = Path(__file__).resolve().parents[1] / "unit" / "snapshots" / "assistant_contract.json"
QUESTION = [{"role": "user", "content": "What changed this week?"}]


def _offline_only() -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )


def _phases() -> dict[str, int]:
    """Each event kind's place in the order the snapshot gives."""
    order = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["chat"]["event_order"]
    return {kind: at for at, kinds in enumerate(order) for kind in kinds}


def _kind(event: dict[str, Any]) -> str:
    return "mirrored" if event.get("mirrored") is True else str(event.get("object"))


async def test_a_whole_and_a_streamed_answer_hold_to_the_pinned_models(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _offline_only()
    org, ns = unique_org("asst-contract"), f"notes-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="viewer", ttl_seconds=TOKEN_TTL_S
    )
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        # An answer reads under a token delegated from its asker's, which is capped by the
        # asker's grant on the namespace.
        grant = {"org": org, "namespace": ns, "subject": "viewer", "role": "viewer"}
        granted = await past_rate_limit(
            lambda: client.post(
                "/v1/grants.create", json=grant, headers={"Authorization": f"Bearer {admin}"}
            )
        )
        assert granted.status_code == 200, granted.text
        await acl_change_adopted_async()

        async def chat(streamed: bool) -> httpx.Response:
            headers = {"Authorization": f"Bearer {viewer}", "X-Loom-Namespace": ns}
            body = {"messages": QUESTION, "stream": streamed}
            return await past_rate_limit(lambda: client.post(ROUTE, json=body, headers=headers))

        whole = await chat(False)
        streamed = await chat(True)

    assert whole.status_code == 200, whole.text
    answer = ChatCompletionAnswer.model_validate(whole.json())
    assert answer.choices[0].message.content and answer.completion.run_id == answer.id

    assert streamed.status_code == 200, streamed.text
    frames = [line[5:].strip() for line in streamed.text.splitlines() if line.startswith("data:")]
    assert frames[-1] == "[DONE]", f"the stream did not end: {frames[-3:]}"
    events: list[dict[str, Any]] = [json.loads(f) for f in frames[:-1]]
    for event in events:
        if (kind := event.get("object")) in CHAT_EVENTS:
            CHAT_EVENTS[kind].model_validate(event)
    phase = _phases()
    kinds = [_kind(e) for e in events]
    assert set(kinds) <= phase.keys(), set(kinds) - phase.keys()
    order = [phase[k] for k in kinds]
    assert order == sorted(order), kinds
    assert kinds[-2:] == ["loom.citations", "loom.done"], kinds[-3:]
