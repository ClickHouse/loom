"""An answer's `live` option is applied and echoed, against a live server with the
assistant on its offline provider.

`assistant.ask`, the whole chat route and the streamed chat route each take `live: false`
and say it back: `live` on the response or on the `loom.citations` event, never named in
`ignored_args`, no step of the answer runs a live operation, and its coverage reports the
live leg skipped as the request filtered it out, which leaves it as complete as the same
question asked with no `live`. A request that sends no `live` gets no echo of it.

The test asks questions, so it runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states
that the server answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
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

OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# The model the offline provider answers as (server/assistant/app/service.py).
OFFLINE_MODEL = "fake-echo-1"
# Longer than the longest an answer may run (`assistant_answer_ttl_s`, at most 3600 s):
# the assistant refuses a token that would expire before its answer could.
TOKEN_TTL_S = 2 * 3600
ROUTE = "/v1/assistant/chat/completions"
QUESTION = "Which tickets are open?"
SKIPPED = {"leg": "live", "state": "skipped", "reason": "filtered_out"}


def assert_live_skipped(coverage: dict[str, Any] | None, plain: dict[str, Any] | None) -> None:
    """`coverage` reports the live leg skipped as filtered out, a narrowing that leaves it
    as complete as `plain`, the coverage of the same question asked with no `live` (None
    when that answer read nothing that reports one)."""
    assert coverage is not None and SKIPPED in coverage["legs"], coverage
    assert coverage["complete"] is (plain["complete"] if plain else True), (coverage, plain)


async def test_live_false_is_applied_and_echoed_on_every_route(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    org, ns = unique_org("asst-live"), f"notes-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    viewer = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="viewer", ttl_seconds=TOKEN_TTL_S
    )
    headers = {"Authorization": f"Bearer {viewer}", "X-Loom-Namespace": ns}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:

        async def sent(path: str, body: dict[str, Any], token: str = viewer) -> httpx.Response:
            sent_headers = {**headers, "Authorization": f"Bearer {token}"}
            r = await past_rate_limit(lambda: client.post(path, json=body, headers=sent_headers))
            assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:400]}"
            return r

        # An answer reads under a token delegated from its asker's, which is capped by
        # the asker's grant on the namespace.
        await sent(
            "/v1/grants.create",
            {"org": org, "namespace": ns, "subject": "viewer", "role": "viewer"},
            admin,
        )
        await acl_change_adopted_async()

        scope = {"org": org, "namespace": ns, "question": QUESTION}
        answer = (await sent("/v1/assistant.ask", {**scope, "live": False})).json()
        assert answer["model"] == OFFLINE_MODEL, "the server's assistant is not its offline one"
        assert answer["live"] is False, answer
        assert "live" not in answer.get("ignored_args", []), answer
        unset = (await sent("/v1/assistant.ask", scope)).json()
        assert unset.get("live") is None, unset
        assert_live_skipped(answer["coverage"], unset["coverage"])

        messages = [{"role": "user", "content": QUESTION}]
        whole = (await sent(ROUTE, {"messages": messages, "loom": {"live": False}})).json()
        assert whole["live"] is False, whole
        plain = (await sent(ROUTE, {"messages": messages})).json()
        assert "live" not in plain, plain
        assert_live_skipped(whole["coverage"], plain["coverage"])

        streamed = await sent(
            ROUTE, {"messages": messages, "stream": True, "loom": {"live": False}}
        )
        frames = [
            line[5:].strip() for line in streamed.text.splitlines() if line.startswith("data:")
        ]
        assert frames[-1] == "[DONE]", f"the stream did not end: {frames[-3:]}"
        events = [json.loads(f) for f in frames[:-1]]
        assert not [e for e in events if "error" in e], events
        [checked] = [e for e in events if e.get("object") == "loom.citations"]
        assert checked["live"] is False, checked
        assert "live.query" not in {step["op"] for step in checked["steps"]}, checked
        assert_live_skipped(checked["coverage"], plain["coverage"])
