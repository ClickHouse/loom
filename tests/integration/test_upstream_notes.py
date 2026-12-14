"""Upstream notes against a live ClickHouse: a memory that rests on another through a
`depends_on` or `derived_from` edge is named as changed by memory.get, search, the
loom_search text, context.pack, memory.stack and memory.for_file once the memory it rests
on is revised, superseded, deleted or expired after it was written, and only then; writing
the edge again (its keep call, through loom_op) settles it.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("upstream")
AGENT = "claude-code"
DECISION = "decisions/ledger-locking"
ASSUMPTION = "assumption/pg-row-locks"
FILE = "src/ledger/locks.py"
QUERY = "ledger writers row lock balance update"


@pytest.fixture
async def ns() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    await get_client().connect()
    return f"upstream-{uuid.uuid4().hex[:8]}"


async def _set(namespace: str, key: str, value: str, **more: Any) -> Any:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    return await handle_memory_set(
        MemorySetInput(
            org=ORG, namespace=namespace, agent=AGENT, memory_key=key, value=value, **more
        )
    )


async def _link(namespace: str, from_key: str, to_key: str, relation: str = "depends_on") -> None:
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import handle_memory_link

    out = await handle_memory_link(
        MemoryLinkInput(
            org=ORG, namespace=namespace, from_key=from_key, to_key=to_key, relation=relation
        )
    )
    assert out.linked


async def _get(namespace: str, key: str = DECISION) -> dict[str, Any]:
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    out = await handle_memory_get(
        MemoryGetInput(org=ORG, namespace=namespace, agent=AGENT, memory_key=key)
    )
    return out.model_dump(mode="json")


async def _rested(namespace: str, decision: str = "Ledger writers take a row lock first.") -> Any:
    """The assumption, the decision resting on it, and the edge between them; the
    second the edge was written has passed."""
    up = await _set(namespace, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(namespace, DECISION, decision, files=[FILE], pinned=True)
    await _link(namespace, DECISION, ASSUMPTION)
    await asyncio.sleep(1.1)
    return up


async def test_a_revised_assumption_is_named_and_a_relink_settles_it(ns: str) -> None:
    await _rested(ns)
    assert "upstream_changes" not in await _get(ns)
    await _set(ns, ASSUMPTION, "Billing moved to Postgres advisory locks for ledger writes.")
    got = await _get(ns)
    (change,) = got["upstream_changes"]
    assert (change["key"], change["relation"], change["change"]) == (
        ASSUMPTION,
        "depends_on",
        "revised",
    )
    assert change["version_then"] != change["version_now"]
    assert change["keep_call"]["op"] == "memory.link"
    assert change["keep_call"]["arguments"]["namespace"] == ns
    assert "degraded" not in got or not got["degraded"]
    # the keep call written again (its reaffirm is the next release's) settles the note
    await _link(ns, DECISION, ASSUMPTION)
    assert "upstream_changes" not in await _get(ns)


async def test_silent_changes_raise_nothing(ns: str) -> None:
    await _rested(ns)
    # the same text again, whitespace edits, and a tag on the upstream
    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(ns, ASSUMPTION, "Billing uses Postgres  row locks\nfor ledger writes.")
    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.", tags=["db"])
    assert "upstream_changes" not in await _get(ns)
    # a relation nobody watches raises nothing either
    await _link(ns, DECISION, "assumption/other", relation="related_to")
    await _set(ns, "assumption/other", "Once.")
    await asyncio.sleep(1.1)
    await _set(ns, "assumption/other", "Twice.")
    assert "upstream_changes" not in await _get(ns)


async def test_a_change_in_the_second_of_the_edge_counts_as_seen(ns: str) -> None:
    """The edge keeps whole seconds: a change written in the second the edge was is taken
    as one its writer saw."""
    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(ns, DECISION, "Ledger writers take a row lock first.")
    await asyncio.sleep(1 - time.time() % 1 + 0.01)  # the start of a second
    await _link(ns, DECISION, ASSUMPTION)
    await _set(ns, ASSUMPTION, "Billing moved to advisory locks.")
    assert "upstream_changes" not in await _get(ns)


async def test_a_superseded_and_a_deleted_upstream(ns: str) -> None:
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    up = await _rested(ns)
    successor = await _set(ns, "assumption/pg-advisory-locks", "Billing uses advisory locks.")
    await memory_repo.supersede_duplicates(
        ORG,
        [
            {
                "memory_id": str(up.memory_id),
                "agent": AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": ASSUMPTION,
                "superseded_by": str(successor.memory_id),
            }
        ],
        namespace=ns,
        strong=True,
    )
    (change,) = (await _get(ns))["upstream_changes"]
    assert change["change"] == "superseded"
    assert change["successor"]["key"] == "assumption/pg-advisory-locks"
    assert change["keep_call"]["arguments"]["successor_key"] == "assumption/pg-advisory-locks"

    # a second decision, resting on the successor, sees it deleted
    other = "decisions/advisory"
    await _set(ns, other, "Ledger writers take an advisory lock.")
    await _link(ns, other, "assumption/pg-advisory-locks", relation="derived_from")
    await asyncio.sleep(1.1)
    await handle_memory_delete(
        MemoryDeleteInput(
            org=ORG, namespace=ns, agent=AGENT, memory_key="assumption/pg-advisory-locks"
        )
    )
    (gone,) = (await _get(ns, other))["upstream_changes"]
    assert (gone["change"], gone["relation"], gone["changed_by"]) == (
        "retired",
        "derived_from",
        None,
    )


async def test_one_hop_only(ns: str) -> None:
    """A change two edges away flags the middle row, not the row resting on it."""
    await _rested(ns)
    await _set(ns, "plans/q3", "Q3 plan relies on the ledger locking decision.")
    await _link(ns, "plans/q3", DECISION)
    await asyncio.sleep(1.1)
    await _set(ns, ASSUMPTION, "Billing moved to advisory locks.")
    assert (await _get(ns))["upstream_changes"]
    assert "upstream_changes" not in await _get(ns, "plans/q3")


async def _surfaces(namespace: str, key: str) -> dict[str, bool]:
    """Whether each read that serves `key` says a memory it rests on changed."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.context_pack import handle_context_pack
    from server.memory.app.for_file import handle_memory_for_file
    from server.memory.app.search.handler import handle_memory_search
    from server.memory.app.stack import handle_memory_stack
    from server.transport.mcp_tools import _memory_section_lines

    label = f"(upstream changed: {ASSUMPTION} "

    def line_of(text: str) -> str:
        return next((ln for ln in text.splitlines() if key in ln), "")

    found = await handle_memory_search(
        MemorySearchInput(org=ORG, namespace=namespace, agent="*", query=QUERY)
    )
    hit = next(h for h in found.results if h.memory_key == key)
    payload = found.model_dump(mode="json")
    search_text = "\n".join(_memory_section_lines(payload, payload["results"], 5))
    pack = {"org": ORG, "namespace": namespace, "agent": AGENT}
    task = await handle_context_pack(ContextPackInput(**pack, mode="task", query=QUERY))
    startup = await handle_context_pack(ContextPackInput(**pack, mode="startup"))
    stack = await handle_memory_stack(MemoryStackInput(**pack))
    entry = next(e for e in stack.entries if e.memory_key == key)
    hook = await handle_memory_for_file(MemoryForFileInput(org=ORG, namespace=namespace, path=FILE))
    (row,) = [h for h in hook.hits if h.memory_key == key]
    guided = [g for g in task.use_guidance if g.citation.endswith(f"/{key}")]
    return {
        "search": bool(hit.upstream_changed)
        and hit.use_guidance is not None
        and "upstream_recheck_needed" in hit.use_guidance.reasons,
        "loom_search": label in line_of(search_text),
        "pack_query": label in line_of(task.sections.get("memories", "")),
        "pack_structured": any(g.upstream_changed for g in guided),
        "startup_listing": label in line_of(startup.sections.get("memories", "")),
        "memory_stack_section": label in line_of(startup.sections.get("memory_stack", "")),
        "memory_stack": entry.use_guidance is not None
        and entry.use_guidance.freshness.upstream == "changed",
        "for_file": row.use_guidance.freshness.upstream == "changed"
        and label in line_of(hook.rendered),
    }


async def test_every_read_names_the_change(ns: str) -> None:
    await _rested(ns)
    for i in range(4):
        await _set(ns, f"notes/ledger-{i}", f"Ledger note {i}: writers row lock balance update.")
    before = await _surfaces(ns, DECISION)
    assert not any(before.values()), before
    await _set(ns, ASSUMPTION, "Billing moved to Postgres advisory locks for ledger writes.")
    assert await _surfaces(ns, DECISION) == dict.fromkeys(before, True)


async def test_search_moves_a_flagged_hit_down(ns: str) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.handler import handle_memory_search

    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(ns, DECISION, "Ledger writers take a row lock before each balance update.")
    await _link(ns, DECISION, ASSUMPTION)
    for i in range(4):
        await _set(ns, f"notes/ledger-{i}", f"Ledger writers note {i} on the balance update.")
    await asyncio.sleep(1.1)
    await _set(ns, ASSUMPTION, "Billing moved to Postgres advisory locks for ledger writes.")
    found = await handle_memory_search(
        MemorySearchInput(org=ORG, namespace=ns, agent="*", query=QUERY, search_mode="lexical")
    )
    hit = next(h for h in found.results if h.memory_key == DECISION)
    assert hit.upstream_changed and hit.upstream_change is not None
    assert hit.upstream_change.key == ASSUMPTION
    assert "upstream_changed_places" in hit.score_components
    # a read for another time carries no note
    past = await handle_memory_search(
        MemorySearchInput(
            org=ORG, namespace=ns, agent="*", query=QUERY, as_of="2999-01-01T00:00:00Z"
        )
    )
    assert not any(h.upstream_changed for h in past.results)


async def test_the_keep_call_settles_through_loom_op_in_each_namespace(
    ns: str, control_plane_url: str, mint_test_token: Any
) -> None:
    """Two namespaces each hold the pair; each note's keep call names its own namespace,
    and sent as it is through loom_op it settles that namespace's note only."""
    import httpx

    other = f"{ns}-b"
    for namespace in (ns, other):
        await _rested(namespace)
    for namespace in (ns, other):
        await _set(namespace, ASSUMPTION, "Billing moved to Postgres advisory locks.")
    calls = {
        namespace: (await _get(namespace))["upstream_changes"][0]["keep_call"]
        for namespace in (ns, other)
    }
    assert calls[ns]["arguments"]["namespace"] == ns
    assert calls[other]["arguments"]["namespace"] == other
    token = mint_test_token(org=ORG, namespaces=[ns, other])
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": calls[ns]},
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as http:
        answer = (await http.post("/mcp", json=call, headers=headers)).json()
    assert "error" not in answer and not answer["result"].get("isError"), answer
    assert "upstream_changes" not in await _get(ns)
    assert (await _get(other))["upstream_changes"]


@pytest.mark.parametrize("lagging", [ASSUMPTION, DECISION])
async def test_a_head_clickhouse_lacks_answers_unknown_under_postgres(
    ns: str, lagging: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a revision of the upstream or of the dependent whose
    ClickHouse rows have not landed is not judged on the history: memory.get names no
    change and says why its notes are partial."""
    from server.core import pg

    pg.enabled() or pytest.skip("needs the Postgres authority")
    from server.memory.store import pg_publish
    from server.observability import degradations
    from server.settings import settings

    await _rested(ns)
    monkeypatch.setattr(settings, "pg_request_lease_seconds", 60)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 500)
    publish = pg_publish.publish

    async def lost_flush(committed: Any, **kw: Any) -> None:
        if committed.rows[0]["memory_key"] != lagging:
            await publish(committed, **kw)

    monkeypatch.setattr(pg_publish, "publish", lost_flush)
    if lagging == DECISION:  # the same claim with a tag: a version that moves no reference
        await _set(ns, DECISION, "Ledger writers take a row lock first.", tags=["ledger"])
    await _set(ns, ASSUMPTION, "Billing moved to Postgres advisory locks for ledger writes.")
    monkeypatch.setattr(pg_publish, "publish", publish)
    with degradations.scoped() as notes:
        got = await _get(ns)
    assert "upstream_changes" not in got
    assert any("upstream_unavailable (projection_lag)" in str(n) for n in notes), notes
