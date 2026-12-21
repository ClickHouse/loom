"""The assistant's per-answer options against a live server: the chat route reads them
from the body's `loom` object and `assistant.ask` from its own fields, a refused value
is the caller's 422 on both surfaces, a `loom` key the server does not read is named in
`ignored_args`, and an answer ends with its completion.

The refusals come before any model call, so they run against any server. The answer
runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states that the server's assistant
answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
`test_assistant_history.py` runs.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted_async
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

ROUTE = "/v1/assistant/chat/completions"
OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# The model the offline provider answers as (server/assistant/app/service.py).
OFFLINE_MODEL = "fake-echo-1"
# Longer than the longest an answer may run: the assistant refuses a token that would
# expire before its answer could.
TOKEN_TTL_S = 2 * 3600


async def test_a_refused_option_is_the_callers_422_on_both_surfaces(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns = unique_org("asst-options"), f"notes-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        route = await past_rate_limit(
            lambda: client.post(
                ROUTE,
                json={"messages": [{"role": "user", "content": "q"}], "loom": {"answer_chars": 0}},
                headers={**headers, "X-Loom-Namespace": ns},
            )
        )
        op = await past_rate_limit(
            lambda: client.post(
                "/v1/assistant.ask",
                json={"org": org, "namespace": ns, "question": "q", "answer_chars": 0},
                headers=headers,
            )
        )
    for refused in (route, op):
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "option_invalid")
        assert "answer_chars" in refused.text
    assert route.json()["detail"]["next_step"] == op.json()["detail"]["next_step"]


async def test_an_answer_takes_its_options_and_ends_with_its_completion(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    org, ns = unique_org("asst-options"), f"notes-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="viewer", ttl_seconds=TOKEN_TTL_S
    )
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    question = [{"role": "user", "content": "What changed this week?"}]
    options = {"answer_chars": 400, "colour": "red"}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        # An answer reads under a token delegated from its asker's, which is capped by the
        # asker's grant on the namespace.
        granted = await past_rate_limit(
            lambda: client.post(
                "/v1/grants.create",
                json={"org": org, "namespace": ns, "subject": "viewer", "role": "viewer"},
                headers={"Authorization": f"Bearer {admin}"},
            )
        )
        assert granted.status_code == 200, granted.text
        await acl_change_adopted_async()

        async def chat(streamed: bool, request_id: str) -> httpx.Response:
            headers = {
                "Authorization": f"Bearer {viewer}",
                "X-Loom-Namespace": ns,
                "X-Request-Id": request_id,
            }
            body = {"messages": question, "stream": streamed, "loom": options}
            return await past_rate_limit(lambda: client.post(ROUTE, json=body, headers=headers))

        whole = await chat(False, "opts-whole")
        assert whole.status_code == 200, whole.text
        answered = whole.json()
        assert answered["ignored_args"] == ["loom.colour"]
        got = answered["completion"]
        assert (got["model"], got["request_id"]) == (OFFLINE_MODEL, "opts-whole")
        # The offline route has a verified price: a tool send without usage may make the
        # cost an estimate, never an unknown.
        assert got["cost_status"] in ("reported", "estimated") and got["steps"] >= 1

        streamed = await chat(True, "opts-stream")
        assert streamed.status_code == 200, streamed.text
        frames = [
            line[5:].strip() for line in streamed.text.splitlines() if line.startswith("data:")
        ]
        assert frames[-1] == "[DONE]", f"the stream did not end: {frames[-3:]}"
        sent: list[dict[str, Any]] = [json.loads(f) for f in frames[:-1]]
        assert [f.get("object") for f in sent[-2:]] == ["loom.citations", "loom.done"], sent[-2:]
        done = sent[-1]
        assert done["ignored_args"] == ["loom.colour"]
        assert done["completion"]["run_id"] == done["id"]
        assert done["completion"]["request_id"] == "opts-stream"
