"""run.reliance: what one run was served beside what its client reported relying on.

A read under a run lists the item at the version the read held; a report of a key
reads beside the versions served and never names one of them; a report with no read
on record says the recall is not recorded, also for a read made with receipts off. The
op answers alike over HTTP, the Python SDK and the CLI, and lists the same items and
states over MCP by name, where an answer leaves out its empty fields. A run id two
namespaces share lists each namespace's own items, and a cut answer keeps the reported
item and each item's highest versions. A run opened in an MCP session also lists the
reads that session made while it was open.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually, overrides_adopted  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_extraction_status_mine import _loom_op, _mint  # noqa: E402
from tests.integration.test_mcp_session_run_scope import (  # noqa: E402
    FACT,
    KEY,
    NOTE,
    PAST_THE_SECOND,
    URI,
    _http,
    _op,
    _read_by_the_pages_statement,
    _stored_fact,
    _subject,
)
from tests.integration.test_mcp_session_run_scope import (  # noqa: E402
    _mint as _session_token,
)
from tests.integration.test_read_receipts import (  # noqa: E402
    ORG,
    _landed,
    _read,
    receipts_switch,  # noqa: F401 — the fixture, used by name
)

pytestmark = pytest.mark.asyncio

FIRST = "the orders cluster keeps seven daily snapshots"
SECOND = "the orders cluster keeps fourteen daily snapshots"
THIRD = "the billing cluster keeps thirty daily snapshots"


def _ns(label: str) -> str:
    return f"rel-{label}-{uuid.uuid4().hex[:6]}"


async def _begin(agent: Any, run_id: str = "") -> str:
    return str((await agent.run.begin(goal="answer a retention question", run_id=run_id))["run_id"])


async def _listed(agent: Any, run: str, revisions: int) -> list[dict[str, Any]]:
    """The run's items once the record holds `revisions` revisions: a receipt is written
    after its answer."""

    async def items() -> list[dict[str, Any]]:
        answer = await agent.run.reliance(run)
        held = sum(len(item["revisions"]) for item in answer["items"])
        return answer["items"] if held >= revisions else []

    return await eventually(items, description=f"{revisions} revisions of {run} are listed")


async def test_an_unreported_read_is_returned_at_its_version(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = _ns("returned")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        run = await _begin(a)
        got = await _read(a, "memory.get", run, memory_key="snapshots")
        await _landed(ch_client, ns, run_id=run)
        answer = await a.run.reliance(run)

    assert (answer["found"], answer["truncated"]) == (True, False)
    [item] = answer["items"]
    assert (item["kind"], item["key"], item["state"]) == ("memory", "snapshots", "returned")
    # a memory version is past 2^53: the wire carries its digits
    assert item["revisions"] == [{"versions": [str(got["version"])]}]
    assert datetime.fromisoformat(item["last_served_at"]).tzinfo is not None


async def test_a_key_only_report_reads_reported_beside_the_versions_served(
    control_plane_url: str,
) -> None:
    from loom import Agent

    ns = _ns("reported")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        run = await _begin(a)
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        first = await _read(a, "memory.get", run, memory_key="snapshots")
        await a.memory.set("snapshots", SECOND, memory_type="semantic")
        second = await _read(a, "memory.get", run, memory_key="snapshots")
        closed = await a.run.complete(run, memories_used=["snapshots"])
        assert closed["used_applied"] == 1, closed
        [item] = await _listed(a, run, revisions=2)

    assert second["version"] > first["version"]
    # the report names a key and no revision: it never reads as a revision served
    assert item["state"] == "reported"
    assert item["revisions"] == [
        {"versions": [str(second["version"])]},
        {"versions": [str(first["version"])]},
    ]


async def test_a_report_without_a_record_is_not_recorded_also_with_receipts_off(
    control_plane_url: str,
    ch_client: Any,
    receipts_switch: httpx.AsyncClient,  # noqa: F811
) -> None:
    from loom import Agent

    ns = _ns("unrecorded")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("never_read", FIRST, memory_type="semantic")
        await a.memory.set("read_while_off", SECOND, memory_type="semantic")
        # a third content: a write that repeats another key's content stores no row
        await a.memory.set("read_while_on", THIRD, memory_type="semantic")
        run = await _begin(a)

        off = {"name": "read_receipts_enabled", "value": False}
        assert (await receipts_switch.post("/v1/admin/settings.set", json=off)).status_code == 200
        await overrides_adopted()
        await _read(a, "memory.get", run, memory_key="read_while_off")

        on = {"name": "read_receipts_enabled", "clear": True}
        assert (await receipts_switch.post("/v1/admin/settings.set", json=on)).status_code == 200
        await overrides_adopted()
        await _read(a, "memory.get", run, memory_key="read_while_on")
        # the later read's receipt has landed, so the earlier one would have by now
        await _landed(ch_client, ns, item_key="read_while_on")

        await a.run.complete(run, memories_used=["never_read", "read_while_off"])
        answer = await a.run.reliance(run)

    states = {item["key"]: item for item in answer["items"]}
    assert [item["key"] for item in answer["items"]] == [
        "never_read",
        "read_while_off",
        "read_while_on",
    ]
    for key in ("never_read", "read_while_off"):
        assert (states[key]["state"], states[key]["revisions"], states[key]["last_served_at"]) == (
            "not_recorded",
            [],
            "",
        )
    assert states["read_while_on"]["state"] == "returned"


async def test_the_sdk_and_the_cli_answer_as_http_and_mcp_by_name_lists_the_same_items_and_states(
    control_plane_url: str, ch_client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from loom import Agent, cli

    ns = _ns("alike")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        # its own content: a write that repeats another key's content stores no row
        await a.memory.set("never_read", SECOND, memory_type="semantic")
        run = await _begin(a)
        await _read(a, "memory.get", run, memory_key="snapshots")
        await _landed(ch_client, ns, run_id=run)
        await a.run.complete(run, memories_used=["snapshots", "never_read"])

        body = {"org": ORG, "namespace": ns, "run_id": run}
        over_http = (await a.transport.post_with_meta("/v1/run.reliance", body)).data
        from_sdk = await a.run.reliance(run)

    capsys.readouterr()
    # the CLI runs its own event loop
    argv = ["call", "run.reliance", f"run_id={run}", "--org", ORG, "--namespace", ns]
    assert await asyncio.to_thread(cli.main, [*argv, "--server", control_plane_url]) == 0
    from_cli = json.loads(capsys.readouterr().out)

    token = _mint(ORG, [ns], f"sa:reliance-{uuid.uuid4().hex[:6]}")
    over_mcp = _loom_op(control_plane_url, token, "run.reliance", {"namespace": ns, "run_id": run})
    assert not over_mcp.get("isError"), over_mcp

    assert {item["key"]: item["state"] for item in over_http["items"]} == {
        "snapshots": "reported",
        "never_read": "not_recorded",
    }
    for answer in (from_sdk, from_cli):
        assert {k: answer[k] for k in ("found", "items", "truncated")} == {
            "found": True,
            "items": over_http["items"],
            "truncated": False,
        }
    listed = over_mcp["structuredContent"]
    assert (listed["found"], listed["truncated"]) == (True, False)
    # an MCP answer leaves out an empty field (docs/reference/mcp.md, Results)
    assert listed["items"] == [
        {k: v for k, v in item.items() if v not in ("", [])} for item in over_http["items"]
    ]


async def test_the_same_run_id_in_another_namespace_lists_that_namespace_only(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    here, there, nowhere = _ns("here"), _ns("there"), _ns("nowhere")
    run = f"rel-shared-{uuid.uuid4().hex[:8]}"
    answers: dict[str, dict[str, Any]] = {}
    for ns, key in ((here, "kept_here"), (there, "kept_there")):
        async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
            await a.memory.set(key, FIRST, memory_type="semantic")
            assert await _begin(a, run) == run
            await _read(a, "memory.get", run, memory_key=key)
            await _landed(ch_client, ns, run_id=run)
    for ns in (here, there, nowhere):
        async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
            answers[ns] = await a.run.reliance(run)

    assert [item["key"] for item in answers[here]["items"]] == ["kept_here"]
    assert [item["key"] for item in answers[there]["items"]] == ["kept_there"]
    # a namespace that holds no such run reads no receipt
    assert answers[nowhere] == {"found": False, "items": [], "truncated": False}


async def test_a_cut_answer_keeps_the_reported_item_and_the_highest_versions(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = _ns("cut")
    now = datetime.now(UTC).replace(microsecond=0)
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("reported_first", FIRST, memory_type="semantic")
        run = await _begin(a)

        def receipt(key: str, version: int, sha256: str, age: timedelta) -> list[Any]:
            return [now - age, ORG, ns, "memory", key, version, sha256, "memory.get", run]

        # 502 items: the reported one is the oldest read, `many` the newest with 34
        # revisions, and 500 between them.
        rows = [receipt("reported_first", 7, "a" * 64, timedelta(hours=2))]
        rows += [
            receipt("many", version, f"{version:064x}", timedelta(seconds=40 - version))
            for version in range(1, 35)
        ]
        rows += [
            receipt(f"item-{i:03d}", 1, f"{1000 + i:064x}", timedelta(minutes=1, seconds=i))
            for i in range(500)
        ]
        ch_client.insert(
            "loom.read_receipts",
            rows,
            column_names=[
                "ts",
                "org",
                "namespace",
                "kind",
                "item_key",
                "version",
                "content_sha256",
                "operation",
                "run_id",
            ],
        )
        await a.run.complete(run, memories_used=["reported_first"])
        answer = await a.run.reliance(run)

    assert answer["truncated"] is True
    items = answer["items"]
    assert len(items) == 500
    assert (items[0]["key"], items[0]["state"]) == ("reported_first", "reported")
    assert items[0]["revisions"] == [{"versions": ["7"]}]
    assert items[1]["key"] == "many"
    assert items[1]["revisions"] == [{"versions": [str(v)]} for v in range(34, 2, -1)]
    # the item read longest ago among the unreported is the one the cut drops
    assert "item-499" not in {item["key"] for item in items}


async def test_a_run_opened_over_mcp_lists_its_sessions_reads(
    control_plane_url: str, ch_client: Any
) -> None:
    """A run opened with `run.begin` in an MCP session names the session's run. The
    session's reads made while it was open carry that label and no id of the run:
    `run.reliance` lists them beside the read that named the run, so a reported key the
    session read is no longer "not recorded". The session's reads before the open and
    after the close are not listed. The answer names the items the statement of
    docs/architecture/read-receipts.md returns for the namespace: a window changed in one
    of the two leaves a read in one answer only."""
    org, ns, session = unique_org("rel-session"), "ns", uuid.uuid4().hex
    token = _session_token(org, ns, _subject())

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        memory_id = await _stored_fact(c, token, org, ns)
        await _op(c, token, session, "knowledge.get", namespace=ns, source_uri=URI)
        await asyncio.sleep(PAST_THE_SECOND)
        begun = await _op(c, token, session, "run.begin", namespace=ns, goal="say when it runs")
        run_id = begun["run_id"]
        # Labelled with the session's run: the op's input has no `run_id`.
        await _op(c, token, session, "memory.get_by_id", memory_id=memory_id)
        await _op(
            c,
            token,
            session,
            "memory.set",
            namespace=ns,
            memory_key=NOTE,
            value=FACT,
            run_id=run_id,
        )

        async def named_read() -> bool:
            note = await _op(
                c, token, session, "memory.get", namespace=ns, memory_key=NOTE, run_id=run_id
            )
            return bool(note["found"])

        await eventually(named_read, description="the run's own row reads back")
        await _op(
            c,
            token,
            session,
            "run.complete",
            namespace=ns,
            run_id=run_id,
            status="completed",
            memories_used=[KEY],
        )
        await asyncio.sleep(PAST_THE_SECOND)
        await _op(c, token, session, "knowledge.get", namespace=ns, source_uri=URI)

        # Every receipt of the session first, so the op is not read before the reads it
        # must leave out are stored.
        async def receipts() -> list[tuple[Any, ...]]:
            rows = ch_client.query(
                "SELECT kind, item_key, run_id FROM loom.read_receipts"
                " WHERE org = {org:String} AND session_id = {session:String} ORDER BY ts",
                parameters={"org": org, "session": session},
            ).result_rows
            named = [row for row in rows if row[2] == run_id]
            return list(rows) if named and len(rows) == 3 + len(named) else []

        stored = await eventually(receipts, description="the session's receipts land")
        answer = await _http(c, token, "run.reliance", org=org, namespace=ns, run_id=run_id)

    # The document was read before the open and after the close, under the session's run.
    assert {(kind, key) for kind, key, label in stored if label != run_id} == {
        ("document", URI),
        ("memory", KEY),
    }
    assert (answer["found"], answer["truncated"]) == (True, False)
    assert [(i["kind"], i["key"], i["state"]) for i in answer["items"]] == [
        ("memory", KEY, "reported"),
        ("memory", NOTE, "returned"),
    ]
    assert all(item["revisions"] for item in answer["items"])
    listed = sorted({(ns, item["kind"], item["key"]) for item in answer["items"]})
    assert listed == sorted(set(_read_by_the_pages_statement(ch_client, org, ns, run_id)))
