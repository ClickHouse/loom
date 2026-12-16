"""Kind state on the reads, and the rows judged alone, end to end.

A namespace without requirement, hypothesis or experiment rows reads no `kind_state` on
any read, a captured proposed decision included. A hypothesis row reads its kind and
status on `memory.get`, `memory.get_by_id`, `memory.list`, `memory.search`,
`context.pack`, `memory.stack` and `memory.for_file`; `memory.search` filters by each of
the three types. Two such rows under two keys are never judged against each other on the
write, however close their texts: both stay active, unmerged and unflagged. Only a
`memory.link contradicts` between two hypotheses opens a conflict, and
`namespace.worklist` lists both rows with their kind.

The refuted status is written through the store in the test process, where the
hypothesis writer will write it. Runs against a real Control Plane + ClickHouse
(LOOM_BASE_URL); the fake embedder and LLM do.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

AGENT = "a"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
CLOSE = "Warming the cache before a deploy doubles the first-minute latency"
QUERY = "warming the cache before a deploy latency"
REFUTED = ["kind-status:refuted", "kind-status-by:exp:cache-run", "kind-status-on:2026-12-14"]
PATH = "src/cache/warm.py"
# Pairs a `semantic` row is judged on: a restatement under another key, two runs whose
# results differ, and two opposed claims.
RESTATED = {"hyp:warm-cache": CLAIM, "hyp:warm-cache-again": f"{CLAIM}."}
_RUN = "Tried: warm the cache before the deploy\nConditions: staging"
RUNS = {
    "exp:warm-cache-1": f"{_RUN}\nResult: p50 latency halved",
    "exp:warm-cache-2": f"{_RUN}\nResult: p50 latency unchanged",
}
OPPOSED = {"hyp:warm-cache": CLAIM, "hyp:cold-cache": CLOSE}
FACTS = {
    "deploy_day": "Deploys go out on Tuesdays after the standup",
    "http_port": "The HTTP port of the staging server is 8123",
    "cache_ttl": "The cache entries of the deploy service live ten minutes",
}


class _Namespace:
    """One namespace of a fresh org, called with an admin token."""

    def __init__(self, agent: Any, org: str, namespace: str) -> None:
        self.agent, self.org, self.namespace = agent, org, namespace

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": self.namespace, "agent": AGENT, **body}
        out: dict[str, Any] = await self.agent.transport.post(f"/v1/{op}", sent)
        return out

    async def set(self, key: str, value: str, memory_type: str, **kw: Any) -> dict[str, Any]:
        return await self.call(
            "memory.set", memory_key=key, value=value, memory_type=memory_type, **kw
        )

    async def search(self, query: str = QUERY, **kw: Any) -> list[dict[str, Any]]:
        out = await self.call("memory.search", query=query, top_k=10, **kw)
        return list(out["results"])

    async def searched(self, keys: set[str], **kw: Any) -> list[dict[str, Any]]:
        """The search's hits once every key in `keys` is among them."""
        hits: list[dict[str, Any]] = []

        async def _all() -> bool:
            nonlocal hits
            hits = await self.search(**kw)
            return {h["memory_key"] for h in hits} >= keys

        await eventually(_all, max_wait=20.0, description=f"{sorted(keys)} searchable")
        return hits

    async def rows(self) -> dict[str, dict[str, Any]]:
        """Each key's live row as `memory.get` serves it."""
        listed = await self.call("memory.list", limit=50)
        return {
            e["memory_key"]: await self.call("memory.get", memory_key=e["memory_key"])
            for e in listed["entries"]
        }


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Namespace]:
    from loom import Agent

    org, namespace = unique_org("kinds"), f"kinds-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    async with Agent(
        org=org, namespace=namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as agent:
        yield _Namespace(agent, org, namespace)


async def _add_tags(org: str, namespace: str, memory_id: str, tags: list[str]) -> None:
    """Write a version of the row holding `tags` as well, through the store."""
    from server.core.ch import get_client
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
    finally:
        await ch.disconnect()
    assert written == 1


def _guidance(pack: dict[str, Any], ns: _Namespace, key: str) -> dict[str, Any]:
    citation = f"memory:{ns.namespace}/{key}"
    lines = [g for g in pack.get("use_guidance") or [] if g["citation"] == citation]
    assert lines, (citation, pack.get("use_guidance"))
    return dict(lines[0])


async def test_a_namespace_without_kinds_reads_no_kind_state(ns: _Namespace) -> None:
    for key, value in FACTS.items():
        await ns.set(key, value, "semantic")
    decision = await ns.set(
        "deploy_window",
        "Deploy only before noon so the cache warms before the traffic peak",
        "decision",
        tags=["decision", "decision:proposed"],
    )
    await ns.searched({"deploy_day", "deploy_window"}, query="deploy cache")

    bodies = {
        "memory.get": await ns.call("memory.get", memory_key="deploy_window"),
        "memory.get fact": await ns.call("memory.get", memory_key="deploy_day"),
        "memory.get_by_id": await ns.call("memory.get_by_id", memory_id=decision["memory_id"]),
        "memory.list": await ns.call("memory.list", limit=50),
        "memory.search": await ns.call("memory.search", query="deploy cache", top_k=10),
        "context.pack": await ns.call("context.pack", mode="task", query="deploy cache"),
        "context.pack startup": await ns.call("context.pack", mode="startup"),
        "memory.stack": await ns.call("memory.stack"),
        "namespace.worklist": await ns.call("namespace.worklist"),
    }
    assert bodies["memory.get"]["stage"] == "undecided"
    assert len(bodies["memory.list"]["entries"]) == 4
    for op, body in bodies.items():
        assert "kind_state" not in json.dumps(body), op


async def test_a_hypothesis_row_reads_its_kind_on_every_read(ns: _Namespace) -> None:
    # Pinned for memory.stack's pinned section, and about a file for memory.for_file.
    written = await ns.set("hyp:warm-cache", CLAIM, "hypothesis", pinned=True, files=[PATH])
    # The stack serves the pin with its state while the hypothesis is open, and leaves it
    # out once refuted: a refuted row is no current context, though search still finds it.
    stack = await ns.call("memory.stack")
    pinned = [e for e in stack["entries"] if e["section"] == "pinned"]
    assert [(e["memory_key"], e["kind_state"]["status"]) for e in pinned] == [
        ("hyp:warm-cache", "open")
    ]
    await _add_tags(ns.org, ns.namespace, written["memory_id"], REFUTED)
    want = {
        "kind": "hypothesis",
        "status": "refuted",
        "status_by": "exp:cache-run",
        "status_on": "2026-12-14",
        "set_aside": None,
    }

    got = await ns.call("memory.get", memory_key="hyp:warm-cache")
    assert got["kind_state"] == want and got["memory_type"] == "hypothesis"
    by_id = await ns.call("memory.get_by_id", memory_id=written["memory_id"])
    assert by_id["kind_state"] == want
    listed = await ns.call("memory.list", limit=10)
    assert [e["kind_state"] for e in listed["entries"]] == [want]
    projected = await ns.call("memory.list", limit=10, fields=["value"])
    assert [e["kind_state"] for e in projected["entries"]] == [want]
    hits = await ns.searched({"hyp:warm-cache"})
    assert hits[0]["kind_state"] == want
    pack = await ns.call("context.pack", mode="task", query=QUERY)
    assert _guidance(pack, ns, "hyp:warm-cache")["kind_state"] == want
    stack = await ns.call("memory.stack")
    assert "hyp:warm-cache" not in [e["memory_key"] for e in stack["entries"]]
    for_file = await ns.call("memory.for_file", path=PATH)
    assert [(h["memory_key"], h["kind_state"]) for h in for_file["hits"]] == [
        ("hyp:warm-cache", want)
    ]


async def test_search_filters_by_each_new_type(ns: _Namespace) -> None:
    rows = {
        "requirement": ("req:warm-cache", f"{CLAIM} must hold for every release"),
        "hypothesis": ("hyp:warm-cache", CLAIM),
        "experiment": ("exp:warm-cache", f"Tried: {CLAIM}\nResult: p50 fell by 40%"),
        "semantic": ("warm_cache", f"The team measured that {CLAIM.lower()}"),
    }
    for memory_type, (key, value) in rows.items():
        await ns.set(key, value, memory_type)
    await ns.searched({key for key, _ in rows.values()})

    status = {"requirement": "", "hypothesis": "open", "experiment": "done"}
    for memory_type, want in status.items():
        hits = await ns.search(memory_type=memory_type)
        assert [h["memory_key"] for h in hits] == [rows[memory_type][0]], memory_type
        assert hits[0]["memory_type"] == memory_type
        assert hits[0]["kind_state"] == {
            "kind": memory_type,
            "status": want,
            "status_by": "",
            "status_on": "",
            "set_aside": None,
        }
    semantic = await ns.search(memory_type="semantic")
    assert [h["memory_key"] for h in semantic] == ["warm_cache"]
    assert "kind_state" not in semantic[0]


async def _written_alone(ns: _Namespace, memory_type: str, rows: dict[str, str]) -> None:
    """Write `rows` in order and check each stays active, unmerged and unflagged."""
    for key, value in rows.items():
        out = await ns.set(key, value, memory_type)
        assert out["memory_key"] == key and out["status"] == "active", out
        assert not out["duplicate_of"] and not out["merged_into_key"], out
        assert out["conflict_verdict"] in ("", "clear") and out["peers"] == [], out
    await ns.searched(set(rows))
    served = await ns.rows()
    assert set(served) == set(rows)
    for key, row in served.items():
        assert row["value"] == rows[key] and row["status"] == "active", row
        assert not row.get("conflict_with") and not row.get("superseded_by"), row
    conflicts = await ns.call("conflicts.list", limit=50)
    assert conflicts["rows"] == []


async def test_two_hypotheses_under_two_keys_are_never_judged_revisions(ns: _Namespace) -> None:
    await _written_alone(ns, "hypothesis", RESTATED)


async def test_two_near_identical_experiments_write_without_conflict(ns: _Namespace) -> None:
    await _written_alone(ns, "experiment", RUNS)


async def test_two_close_hypotheses_write_without_conflict(ns: _Namespace) -> None:
    await _written_alone(ns, "hypothesis", OPPOSED)


@pytest.mark.parametrize("rows", [RESTATED, RUNS, OPPOSED], ids=["restated", "runs", "opposed"])
async def test_the_same_pairs_typed_semantic_are_judged(
    ns: _Namespace, rows: dict[str, str]
) -> None:
    """The control for the three cases above: written as `semantic` rows, the second row of
    each pair is merged into the first or flagged against it."""
    (first, value), (second, other) = rows.items()
    await ns.set(first, value, "semantic")
    out = await ns.set(second, other, "semantic")
    assert out["duplicate_of"] or out["merged_into_key"] or out["conflict_verdict"] == "conflict"


async def test_a_contradicts_link_between_two_hypotheses_opens_a_conflict(
    ns: _Namespace,
) -> None:
    await ns.set("hyp:warm-cache", CLAIM, "hypothesis")
    await ns.set("hyp:cold-cache", CLOSE, "hypothesis")
    out = await ns.call(
        "memory.link",
        from_key="hyp:warm-cache",
        to_key="hyp:cold-cache",
        relation="contradicts",
        explanation="One says the warm-up halves the latency, the other that it doubles it.",
    )
    assert out["relation"] == "contradicts" and out["conflict_opened"] is True

    keys = {"hyp:warm-cache", "hyp:cold-cache"}

    async def _both_conflicted() -> bool:
        rows = (await ns.call("conflicts.list", limit=50))["rows"]
        return {r["memory_key"] for r in rows} >= keys

    await eventually(_both_conflicted, max_wait=10.0, description="both hypotheses conflicted")
    listed = await ns.call("namespace.worklist")
    items = [i for i in listed["items"] if i["memory_key"] in keys]
    assert {i["memory_key"] for i in items} == keys, listed
    for item in items:
        assert item["memory_type"] == "hypothesis"
        assert item["kind_state"] == {
            "kind": "hypothesis",
            "status": "open",
            "status_by": "",
            "status_on": "",
            "set_aside": None,
        }
