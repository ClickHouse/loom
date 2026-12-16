"""Refuted and set-aside rows, end to end: every printed line that serves one carries its
label under one legend, its use guidance is inspect-only with its own reason, a search
serves it below a current row of equal relevance, and session start leaves it out.

The state tags are written through the store in the test process and copied onto the
row's vector rows, as the kind writers write them. Runs against a real Control Plane +
ClickHouse (LOOM_BASE_URL); the fake embedder and LLM do.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.memory.domain.served_label import REFUTED_PART, SET_ASIDE_PART
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

AGENT = "a"
PATH = "src/cache/warm.py"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
QUERY = "warming the cache before a deploy"
REFUTED_TAGS = ["kind-status:refuted", "kind-status-by:exp:cache-run", "kind-status-on:2026-12-14"]
REFUTED = "(refuted by exp:cache-run, 14 Dec)"
ASIDE_TAGS = ["set-aside:constraint", "set-aside-on:2026-12-15", "set-aside-note:infra budget cut"]
ASIDE = '(set aside: a constraint, "infra budget cut", 15 Dec)'


class _Namespace:
    """One namespace of a fresh org, called with an admin token."""

    def __init__(self, agent: Any, org: str, namespace: str) -> None:
        self.agent, self.org, self.namespace = agent, org, namespace

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": self.namespace, "agent": AGENT, **body}
        out: dict[str, Any] = await self.agent.transport.post(f"/v1/{op}", sent)
        return out

    async def write(
        self, key: str, value: str, memory_type: str, tags: list[str], **kw: Any
    ) -> str:
        """Write the row, then its state tags as the kind writers do; its memory id."""
        out = await self.call(
            "memory.set", memory_key=key, value=value, memory_type=memory_type, **kw
        )
        await _with_tags(self.org, self.namespace, out["memory_id"], tags)
        return str(out["memory_id"])

    async def searched(self, keys: set[str], **kw: Any) -> dict[str, Any]:
        """The search's answer once every key in `keys` is among its hits."""
        answer: dict[str, Any] = {}

        async def _all() -> bool:
            nonlocal answer
            answer = await self.call("memory.search", query=QUERY, top_k=10, **kw)
            return {h["memory_key"] for h in answer["results"]} >= keys

        await eventually(_all, max_wait=20.0, description=f"{sorted(keys)} searchable")
        return answer


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Namespace]:
    from loom import Agent

    org, namespace = unique_org("kindlabels"), f"kindlabels-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    async with Agent(
        org=org, namespace=namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as agent:
        yield _Namespace(agent, org, namespace)


async def _with_tags(org: str, namespace: str, memory_id: str, tags: list[str]) -> None:
    """Write a version of the row holding `tags` as well, and copy its tags onto its vector
    rows, which a search leg reads them from."""
    from server.core.ch import get_client
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads
    from server.memory.store.embeddings import mirror_status_to_embeddings
    from server.memory.store.lifecycle import write_versions_by_ids

    ch = get_client()
    await ch.connect()
    try:
        written = await write_versions_by_ids(
            org,
            [memory_id],
            lambda row: {"tags": [*row.tags, *tags]},
            namespace=namespace,
            ch=ch,
            strong=True,
        )
        assert written == 1
        head = await reads.get_by_id(
            memory_id, scope=WHOLE_NAMESPACE, org=org, namespace=namespace, ch=ch, strong=True
        )
        assert head is not None and set(tags) <= set(head.tags)
        await mirror_status_to_embeddings(
            [head.model_dump()], ch=ch, strict=True, sequential=True, carry=("tags",)
        )
    finally:
        await ch.disconnect()


def _guidance(pack: dict[str, Any], ns: _Namespace, key: str) -> dict[str, Any]:
    citation = f"memory:{ns.namespace}/{key}"
    lines = [g for g in pack.get("use_guidance") or [] if g["citation"] == citation]
    assert lines, (citation, pack.get("use_guidance"))
    return dict(lines[0]["use_guidance"])


async def test_a_refuted_hypothesis_is_labelled_on_every_read(ns: _Namespace) -> None:
    await ns.write("hyp:warm-cache", CLAIM, "hypothesis", REFUTED_TAGS, files=[PATH])

    answer = await ns.searched({"hyp:warm-cache"}, render="reader")
    (hit,) = [h for h in answer["results"] if h["memory_key"] == "hyp:warm-cache"]
    assert hit["kind_state"]["status"] == "refuted"
    assert hit["use_guidance"]["next_step"] == "inspect_only"
    assert hit["use_guidance"]["reasons"][0] == "evidence_refuted"
    assert REFUTED in answer["reader_block"] and REFUTED_PART in answer["reader_block"]

    pack = await ns.call("context.pack", mode="task", query=QUERY)
    assert REFUTED in pack["rendered"] and REFUTED_PART in pack["rendered"]
    assert _guidance(pack, ns, "hyp:warm-cache")["reasons"][0] == "evidence_refuted"

    for_file = await ns.call("memory.for_file", path=PATH)
    assert [h["memory_key"] for h in for_file["hits"]] == ["hyp:warm-cache"]
    assert REFUTED in for_file["rendered"] and REFUTED_PART in for_file["rendered"]
    assert for_file["hits"][0]["use_guidance"]["reasons"][0] == "evidence_refuted"


async def test_a_set_aside_row_is_findable_and_ranked_below(ns: _Namespace) -> None:
    # The set-aside row is the closer match: only its state puts it below the current one.
    await ns.write("exp:warm-cache", f"{QUERY} halves the latency", "experiment", ASIDE_TAGS)
    await ns.call("memory.set", memory_key="warm_cache_note", value=CLAIM, memory_type="semantic")

    answer = await ns.searched({"exp:warm-cache", "warm_cache_note"}, explain=True)
    keys = [h["memory_key"] for h in answer["results"]]
    assert keys.index("warm_cache_note") < keys.index("exp:warm-cache")
    (aside,) = [h for h in answer["results"] if h["memory_key"] == "exp:warm-cache"]
    assert aside["score_components"]["not_current_places"] < 0
    assert aside["kind_state"]["set_aside"]["reason"] == "constraint"
    assert (aside["use_guidance"]["next_step"], aside["use_guidance"]["reasons"][0]) == (
        "inspect_only",
        "not_pursued",
    )
    reader = await ns.call("memory.search", query=QUERY, top_k=10, render="reader")
    assert ASIDE in reader["reader_block"] and SET_ASIDE_PART in reader["reader_block"]


async def test_neither_appears_in_the_primer(ns: _Namespace) -> None:
    # Pinned, so session start and the stack would list each first if they listed it.
    await ns.write("hyp:warm-cache", CLAIM, "hypothesis", REFUTED_TAGS, pinned=True)
    await ns.write("exp:warm-cache", f"Tried: {QUERY}", "experiment", ASIDE_TAGS, pinned=True)
    await ns.call(
        "memory.set", memory_key="hyp:open", value=f"{CLAIM} on Fridays", memory_type="hypothesis"
    )
    await ns.searched({"hyp:warm-cache", "exp:warm-cache", "hyp:open"})

    startup = await ns.call("context.pack", mode="startup")
    assert "hyp:open" in startup["rendered"]
    for key in ("hyp:warm-cache", "exp:warm-cache"):
        assert key not in startup["rendered"], key
    assert REFUTED_PART not in startup["rendered"] and SET_ASIDE_PART not in startup["rendered"]
    stack = await ns.call("memory.stack")
    assert not {"hyp:warm-cache", "exp:warm-cache"} & {e["memory_key"] for e in stack["entries"]}
