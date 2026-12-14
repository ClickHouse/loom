"""Living documents call no model. Reading documents as files leaves the provider counters
on each call's `loom.agent_events` row (`llm_calls`, `model`, the token counts) at zero; a
document write that anchors its sections, the `code_doc_anchors` follow pass that marks
one, and the reads of the document ask the model provider for nothing (`anchored_repo`
records and refuses every completion).

The anchoring case runs its handlers in-process; it skips without LOOM_CH_HOST (house
rule).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._anchored_repo import Anchored, anchored_repo
from tests.integration._eventually import wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org

ORG = unique_org("knomodel")
BILLING = "src/billing.py"
CHARGE = "def charge(card, amount):\n    return amount + 1\n"
TEXT = "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\nCall `charge`.\n"


def test_browse_grep_and_covering_call_no_model(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A folder listing, a line range, a grep and a coverage lookup each record a request
    row with no model, no completion and no embedded or generated token. Fails when one
    of them reaches an LLM or an embedder. The server under test has no repository, so
    the lookup stops at the repository; `test_knowledge_covering.py` runs one through
    its anchors, documents and marks in process."""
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
        "knowledge.covering": post("knowledge.covering", repo="acme/none", path="src/a.py"),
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

    spent = wait_until(recorded, description="the event rows of the four reads")
    assert spent == dict.fromkeys(reads, ("", 0, 0, 0, 0)), spent


@pytest.fixture
async def anchored(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Anchored]:
    async with anchored_repo(ORG, tmp_path, monkeypatch, {BILLING: CHARGE}) as env:
        yield env


@pytest.mark.asyncio
async def test_writes_passes_and_reads_make_no_model_call(anchored: Anchored) -> None:
    from server.knowledge.api.models_knowledge import (
        KnowledgeGetInput,
        KnowledgeListInput,
        KnowledgeOutlineInput,
    )
    from server.knowledge.app.document_reads import (
        handle_knowledge_get,
        handle_knowledge_list,
        handle_knowledge_outline,
    )

    await anchored.write(TEXT)
    await anchored.follow()
    await anchored.commit({BILLING: CHARGE.replace("+ 1", "+ 2")})
    await anchored.follow()
    assert set(await anchored.marks()) == {"Billing"}
    await anchored.write(TEXT.replace("Call `charge`.", "Call `charge`; it adds two."))
    ns, uri = anchored.ns, anchored.uri
    with anchored.writer():
        await handle_knowledge_outline(KnowledgeOutlineInput(org=ORG, namespace=ns, source_uri=uri))
        await handle_knowledge_get(KnowledgeGetInput(org=ORG, namespace=ns, source_uri=uri))
        listed = await handle_knowledge_list(KnowledgeListInput(org=ORG, namespace=ns))
    assert [d.source_uri for d in listed.rows] == [uri]
    assert anchored.model_calls == []
