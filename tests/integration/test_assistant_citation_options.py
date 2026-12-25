"""`assistant.ask` applies its citation options, against a live server with the assistant
on its offline provider: `citation_retry` and `require_quotes` are never named in
`ignored_args`, and a field the op does not have still is.

The test asks a question, so it runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states
that the server answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
`test_assistant_history.py` runs.
"""

from __future__ import annotations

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
OPTIONS = {"citation_retry": False, "require_quotes": True}


async def test_assistant_ask_applies_its_citation_options_and_names_an_unknown_field(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    org, ns = unique_org("asst-cite-options"), f"notes-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    viewer = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="viewer", ttl_seconds=TOKEN_TTL_S
    )

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:

        async def sent(path: str, body: dict[str, Any], token: str = viewer) -> dict[str, Any]:
            headers = {"Authorization": f"Bearer {token}"}
            r = await past_rate_limit(lambda: client.post(path, json=body, headers=headers))
            assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:400]}"
            answered: dict[str, Any] = r.json()
            return answered

        # An answer reads under a token delegated from its asker's, which is capped by
        # the asker's grant on the namespace.
        await sent(
            "/v1/grants.create",
            {"org": org, "namespace": ns, "subject": "viewer", "role": "viewer"},
            admin,
        )
        await acl_change_adopted_async()

        scope = {"org": org, "namespace": ns, "question": "Which tickets are open?"}
        answer = await sent("/v1/assistant.ask", {**scope, **OPTIONS, "quote_mode": "strict"})
    assert answer["model"] == OFFLINE_MODEL, "the server's assistant is not its offline one"
    ignored = set(answer.get("ignored_args", []))
    assert "quote_mode" in ignored, answer
    assert not ignored & OPTIONS.keys(), answer
