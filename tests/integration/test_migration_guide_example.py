"""The worked example of docs/guides/migrate-agent-framework.md, run as printed against the
server under test: the guide's JSON lines imported by its commands, a dry run first, then
its near-duplicates previewed and merged; the report published twice through the
example's `publish_report` and stored once; then found and read whole over MCP on the
connection the guide opens, following each `cut.next` to the end.

Skips unless the server runs the fake model: the merge preview makes one model call."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.memory.domain.import_keys import IMPORT_KEY_PREFIX, import_key
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._guide_commands import LoomCall, filled, printed_commands
from tests.integration._migration_guide import (
    EXAMPLE,
    GUIDE,
    GUIDE_PAGE,
    GuideWorld,
    blocks,
    call,
    guide_world,
    mcp_tool,
    report_body,
)
from tests.unit._docs_tables import section

pytestmark = pytest.mark.slow

SECTION = "## Worked example"
# The connection the guide opens for the search and the fetch.
_CONNECTION = re.compile(r"`\?toolset=([\w+]+)&reply_chars=(\d+)`")
MAX_PAGES = 20


def _instant(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _listed(world: GuideWorld, prefix: str = "") -> dict[str, dict[str, Any]]:
    """The agent's live memories under `prefix`, by key."""
    body = {"agent": world.agent, "prefix": prefix, "limit": 100}
    return {e["memory_key"]: e for e in call(world, "memory.list", body)["entries"]}


def _health(base: str) -> dict[str, Any]:
    return dict(httpx.get(f"{base}/v1/health", timeout=10).json())


def _saved_notes(folder: Path) -> dict[str, dict[str, Any]]:
    """The guide's JSON lines saved in `folder` as `notes.jsonl`, as the guide says: each
    row by the key the import stores it under."""
    (notes,) = blocks("jsonl")
    (folder / "notes.jsonl").write_text(notes, encoding="utf-8")
    return {import_key(r["value"]): r for r in map(json.loads, notes.splitlines())}


def _clusters(path: Path) -> list[dict[str, Any]]:
    """The clusters of the preview `loom memory consolidate --out` wrote to `path`."""
    return list(json.loads(path.read_text(encoding="utf-8"))["consolidated"])


def _example() -> Any:
    spec = importlib.util.spec_from_file_location("migrate_agent_framework_example", EXAMPLE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_worked_example_runs_as_printed(
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import Agent

    from server.core import pg
    from server.memory.app.pg_delivery import deliver_namespace

    health = _health(control_plane_url)
    if not (health.get("fake_llm") or health.get("llm_provider") == "fake"):
        pytest.skip("the merge preview makes a model call: run the server on the fake model")
    under_pg = health.get("storage_authority") == "postgres" and pg.enabled()
    world = guide_world(control_plane_url, mint_test_token)
    loom = LoomCall(world.base, world.token, monkeypatch, tmp_path, capsys)
    monkeypatch.chdir(tmp_path)
    rows = _saved_notes(tmp_path)
    assert len(rows) == 3
    words = {"namespace": world.namespace, "agent": world.agent}
    dry_run, imported, preview, merge = printed_commands(GUIDE_PAGE, section=SECTION)

    # The dry run makes every check and writes nothing.
    out = (await loom.run_text(filled(dry_run, words))).splitlines()
    assert {"rows 3", "duplicates 0", "secret holds 0", "would write 3"} <= set(out), out
    assert _listed(world, IMPORT_KEY_PREFIX) == {}

    # The import stores each row under its key, as written and from where.
    out = (await loom.run_text(filled(imported, words))).splitlines()
    assert {"rows 3", "written 3"} <= set(out), out

    async def _imported() -> dict[str, dict[str, Any]] | None:
        found = _listed(world, IMPORT_KEY_PREFIX)
        return found if found.keys() == rows.keys() else None

    stored = await eventually(_imported, max_wait=30, description="the three imported rows")
    for key, row in rows.items():
        entry = stored[key]
        assert _instant(entry["valid_at"]) == _instant(row["valid_at"]), entry
        assert entry["source_trace"] == row["source_trace"], entry
        got = call(world, "memory.get", {"agent": world.agent, "memory_key": key})
        assert got["source_class"] == "imported", got

    # The preview finds the three rows as one cluster.
    async def _previewed() -> list[dict[str, Any]] | None:
        if under_pg:
            # A write may answer at its commit, before the server's lanes publish it.
            await deliver_namespace(world.org, world.namespace)
        await loom.run_text(filled(preview, words))
        clusters = _clusters(tmp_path / "clusters.json")
        return clusters if len(clusters) == 1 and len(clusters[0]["members"]) == 3 else None

    async with _in_process.stores() if under_pg else contextlib.nullcontext():
        (cluster,) = await eventually(
            _previewed, max_wait=90, interval=2, description="one cluster of the three rows"
        )
    assert {m["memory_key"] for m in cluster["members"]} == rows.keys()

    # Merging the cluster by its hash leaves its merged memory alone.
    digest = cluster["cluster_hash"]
    out = (await loom.run_text(filled(merge, {**words, "hash": digest}))).splitlines()
    (line,) = [x for x in out if x.startswith(f"applied: {digest} -> ")]
    assert line.endswith(", 3 retired"), out
    merged = line.removeprefix(f"applied: {digest} -> ").removesuffix(", 3 retired")

    async def _merged() -> bool:
        return _listed(world).keys() == {merged}

    await eventually(_merged, max_wait=30, description="the merged memory alone")

    # The report is published twice and stored once, with an empty label.
    example, body = _example(), report_body()
    source_uri = "reports/nightly-export.md"
    async with Agent(
        world.org, world.namespace, world.agent, api_key=world.token, base_url=world.base
    ) as agent:
        first = await example.publish_report(agent, source_uri, example.TITLE, body)
        again = await example.publish_report(agent, source_uri, example.TITLE, body)
        doc = await agent.knowledge.get(source_uri)
    assert again == first
    assert first["label_checked"] is True and first["input_namespaces"] == [], first
    assert doc is not None and doc["revision"] == 1, doc

    # The search finds it, and the fetch reads it whole a page at a time.
    match = _CONNECTION.search(section(GUIDE, SECTION))
    assert match, "the worked example opens no connection"
    toolset, reply_chars = match.group(1), int(match.group(2))
    values = {"report title": example.TITLE, "namespace": world.namespace, "source_uri": source_uri}
    search, fetch = (json.loads(filled([b], values)[0]) for b in blocks("json"))

    async def _found() -> list[dict[str, Any]] | None:
        answer = mcp_tool(world, "loom_search", search, toolset=toolset, reply_chars=reply_chars)
        hits = list((answer.get("knowledge") or {}).get("results") or [])
        return hits if source_uri in {h["source_uri"] for h in hits} else None

    hits = await eventually(_found, max_wait=60, interval=1, description="the report found")
    assert {h["namespace"] for h in hits} == {world.namespace}, hits

    pages = [mcp_tool(world, "loom_fetch", fetch, toolset=toolset, reply_chars=reply_chars)]
    while (step := (pages[-1].get("cut") or {}).get("next")) is not None:
        assert step["tool"] == "loom_fetch" and len(pages) < MAX_PAGES, step
        pages.append(
            mcp_tool(
                world, step["tool"], step["arguments"], toolset=toolset, reply_chars=reply_chars
            )
        )
    assert len(pages) >= 3, [p.get("range") for p in pages]
    assert not any(p["complete"] for p in pages[:-1]) and pages[-1]["complete"] is True
    assert "".join(p["content"] for p in pages) == body
    assert pages[-1]["range"]["char_end"] == pages[-1]["body_total"] == len(body)
