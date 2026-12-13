"""Reading documents as files calls no model: the provider counters on each call's
`loom.agent_events` row (`llm_calls`, `model`, the token counts) stay at zero."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._eventually import wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org


def test_browse_and_grep_call_no_model(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A folder listing, a line range and a grep each record a request row with no model,
    no completion and no embedded or generated token. Fails when one of them reaches an
    LLM or an embedder."""
    org = unique_org("docs-no-model")
    ns = f"kb-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="no-model")

    def post(op: str, **body: Any) -> httpx.Response:
        payload = {"org": org, "namespace": ns, **body}
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{control_plane_url}/v1/{op}",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
        )
        assert r.status_code == 200, f"{op}: {r.text[:400]}"
        return r

    post("knowledge.add", source_uri="docs/adr/0001.md", content="# ADR\nKeep the token.\n")
    reads = {
        "knowledge.list": post("knowledge.list", uri_prefix=["docs/"], delimiter="/"),
        "knowledge.get": post(
            "knowledge.get", source_uri="docs/adr/0001.md", lines={"start": 1, "end": 2}
        ),
        "knowledge.grep": post("knowledge.grep", pattern="token", mode="regex", ignore_case=True),
    }
    assert reads["knowledge.grep"].json()["lines"], reads["knowledge.grep"].text

    def recorded() -> dict[str, tuple] | None:
        rows = ch_client.query(
            "SELECT operation, model, llm_calls, input_tokens, output_tokens, embedding_tokens"
            " FROM loom.agent_events WHERE org = {org:String} AND namespace = {ns:String}"
            " AND request_id IN {rids:Array(String)}",
            parameters={
                "org": org,
                "ns": ns,
                "rids": [r.headers["X-Request-Id"] for r in reads.values()],
            },
        ).result_rows
        return {row[0]: tuple(row[1:]) for row in rows} if len(rows) == len(reads) else None

    spent = wait_until(recorded, description="the event rows of the three reads")
    assert spent == dict.fromkeys(reads, ("", 0, 0, 0, 0)), spent
