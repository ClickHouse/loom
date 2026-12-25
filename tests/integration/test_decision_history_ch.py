"""A decision's versions on `memory.history` on the real schema: three versions mined out of
order list by said time beside the key's memory versions, the current one last, the version
mined after a later one holding no memory version, each with the source that said it; a
later page lists no version. Over HTTP, the Python SDK, `loom call` and MCP's `loom_op`
the versions are the same, and `memory.redact` of the row a version names scrubs it.

Documents and mining run in-process with the fleet gates open. Skips without LOOM_CH_HOST,
and the case of every surface also without LOOM_BASE_URL.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import unique_org
from tests.integration.past_time_scenarios._harness import ROOT, Store

pytestmark = pytest.mark.asyncio

NS = v.NS


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose and every live server past the lineage marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    return unique_org("dhistory")


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def _history(org: str, key: str, *, limit: int = 50, cursor: str | None = None) -> Any:
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app.curation import handle_memory_history
    from server.memory.domain.lineage import EXTRACTOR_AGENT

    return await handle_memory_history(
        MemoryHistoryInput(
            org=org,
            namespace=NS,
            agent=EXTRACTOR_AGENT,
            memory_key=key,
            limit=limit,
            cursor=cursor,
        )
    )


async def _three_versions(org: str) -> tuple[str, list[str]]:
    """The key of a decision mined as v1, v3, then v2 by said time, and the record ids of
    v1, v2 and v3."""
    key = v.key()
    t1, t2, t3 = _days_ago(3), _days_ago(2), _days_ago(1)
    citation = f"knowledge:{NS}/design/first.md#{v.SECTION}"
    seeded = await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.THREE, valid_at=t1)
    assert seeded == key
    await lineage.record_mined(org, NS, key, NS, "design/first.md", v.SECTION, v.THREE)
    v1 = v.active(await v.records_of(org, NS, key))
    assert v.action(await v.mine(org, NS, "design/third.md", v.doc(v.SEVEN), at=t3), key) == (
        "version"
    )
    v3 = v.active(await v.records_of(org, NS, key))
    await asyncio.sleep(1.1)
    assert v.action(await v.mine(org, NS, "design/second.md", v.doc(v.FIVE), at=t2), key) == (
        "history"
    )
    (v2,) = [rid for rid in await v.records_of(org, NS, key) if rid not in (v1, v3)]
    return key, [v1, v2, v3]


async def test_versions_mined_out_of_order_list_by_said_time(org: str) -> None:
    """Fails when `decision_versions` does not list the three versions by said time with
    the latest current, when the version mined after a later one names a memory version
    or another writer than the mining worker, when a version's memory versions are not
    among the rows, when the rows stop reading newest first, or when a later page lists
    any version."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    key, ids = await _three_versions(org)
    out = await _history(org, key)
    got = out.decision_versions
    assert [x.version_id for x in got] == ids
    assert [(x.current, x.superseded) for x in got] == [(False, True), (False, True), (True, False)]
    words = [n for x, n in zip(got, ("three", "five", "seven"), strict=True) if n in x.statement]
    assert words == ["three", "five", "seven"]
    assert got[1].memory_versions == []
    listed = [r.version for r in out.rows]
    assert listed == sorted(listed, reverse=True)
    assert got[0].memory_versions and got[2].memory_versions
    assert set(got[0].memory_versions + got[2].memory_versions) <= {
        r.version_text for r in out.rows
    }
    assert {x.changed_by for x in got} == {SYNC_WORKER_ACTOR}
    assert [[s.stance for s in x.lineage] for x in got[1:]] == [["changes"], ["changes"]]

    first = await _history(org, key, limit=1)
    assert first.next_cursor is not None and first.decision_versions
    later = await _history(org, key, limit=1, cursor=first.next_cursor)
    assert later.decision_versions == []


def _shown(answer: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Each decision version as every surface must answer it; MCP leaves an empty field
    out of its answer."""
    return [
        (
            x["version_id"],
            x.get("said_at"),
            x.get("current", False),
            x.get("superseded", False),
            x.get("statement", ""),
            x.get("changed_by", ""),
            x.get("memory_versions", []),
            [(s["origin"], s.get("stance", ""), s.get("said_at")) for s in x.get("lineage", [])],
        )
        for x in answer.get("decision_versions", [])
    ]


async def _loom_call(store: Store, op: str, body: dict[str, Any]) -> Any:
    """`loom call` of `op` as a subprocess with an empty home: the parsed answer."""

    def run() -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as home:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": home,
                "PYTHONPATH": str(ROOT / "sdk" / "python"),
                "LOOM_API_KEY": store.token,
            }
            argv = ["call", op, "--data", json.dumps(body), "--server", store.base_url]
            return subprocess.run(
                [sys.executable, "-m", "loom", *argv],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )

    done = await asyncio.to_thread(run)
    assert done.returncode == 0, f"loom call {op}: {done.stdout[-400:]} {done.stderr}"
    return json.loads(done.stdout)


async def test_every_surface_lists_the_same_versions_and_a_named_row_redacts(
    org: str, control_plane_url: str
) -> None:
    """Fails when `memory.history` over HTTP, the Python SDK, `loom call` or MCP's
    `loom_op` lists other versions than the in-process read, when a version's
    `memory_versions` names no row's `version_text`, or when `memory.redact` of the row a
    version names is refused or leaves that version's text served."""
    from loom import Agent

    from server.memory.domain.lineage import EXTRACTOR_AGENT

    key, ids = await _three_versions(org)
    store = Store(control_plane_url, org)
    body = {"org": org, "namespace": NS, "agent": EXTRACTOR_AGENT, "memory_key": key}
    http = await store.ok("memory.history", **body)
    async with Agent(
        org=org, namespace=NS, agent=EXTRACTOR_AGENT, base_url=store.base_url, api_key=store.token
    ) as agent:
        sdk = await agent.call("memory.history", body)
    cli = await _loom_call(store, "memory.history", body)
    mcp = await store.mcp("loom_op", {"op": "memory.history", "arguments": body})
    shown = _shown(http)
    assert [x[0] for x in shown] == ids
    in_process = (await _history(org, key)).model_dump(mode="json")
    legs = {"in_process": in_process, "sdk": sdk, "cli": cli, "mcp": mcp["structuredContent"]}
    assert {name: _shown(answer) for name, answer in legs.items()} == dict.fromkeys(legs, shown)

    rows = {r["version_text"]: r for r in http["rows"]}
    named = http["decision_versions"][0]["memory_versions"][0]
    redacted = await store.ok(
        "memory.redact", memory_id=rows[named]["memory_id"], version=named, reason="a test"
    )
    assert redacted["redacted"], redacted
    after = await store.ok("memory.history", **body)
    assert {r["version_text"]: r for r in after["rows"]}[named]["redacted_at"], after["rows"]
    kept = [x["version_id"] for x in after["decision_versions"]]
    assert kept[-2:] == ids[1:], kept
    assert [x for x in after["decision_versions"] if "three" in x.get("statement", "")] == []
