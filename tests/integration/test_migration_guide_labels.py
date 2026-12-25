"""The labels examples of docs/guides/migrate-agent-framework.md (`stage_one`, `stage_two`,
`publish_unlabelled`) run as shipped by bot x of `label_world`, on a client built with
`require_write_labels`.

Stage one reads the restricted namespace `r1` under its run and writes its ledger into the
company-wide `c`, labelled with `r1`. Stage two, a new client, begins its run under stage
one's and writes a summary into `c` that carries the same label: a reader of `c` that does
not read `r1` finds it neither by search nor in the listing, and one that reads both finds
it in each. An empty label after the run read `r1` is refused and stores nothing. A
pending label is sent again by the SDK after the wait it was told, under the same
idempotency key, and stored once. A server that does not apply `parent_run` stops stage
two before it writes.

Reads take the label scope boot installs, so a labelled row reaches the readers of its
label. Skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from loom import Agent, NotAppliedError, ValidationError

from server.core.errors import DerivationPendingError
from tests.integration._eventually import eventually
from tests.integration._migration_guide import Refusing, Spy, load_example
from tests.integration.label_world import BASE_URL, World
from tests.integration.label_world import world as world

pytestmark = [pytest.mark.slow, pytest.mark.asyncio]

example = load_example("migrate_agent_framework_labels")

QUERY = "export retry policy"
READ_URI = "kb/export-retries.md"
LEDGER = "ledger/export-retries"
SUMMARY_URI = "kb/export-retries-summary.md"
SUMMARY = "Summary: the export retry policy pages the data team after the third failure."


@pytest.fixture(autouse=True)
def labelled_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The label scope loader boot installs, with the memory plane's writer rules; put
    back after."""
    from server.auth import namespace_labels
    from server.core import label_scope
    from server.memory.app import run_reads

    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    namespace_labels.install(bot_of=run_reads.bot_family)


@pytest_asyncio.fixture
async def seeded(world: World) -> AsyncIterator[World]:
    """The world with one document in `r1` the query finds, written by a writer of `r1`."""
    from server.auth.jwt import mint_token

    owner = mint_token(
        "owner@example.com",
        world.org,
        ["r1"],
        [],
        ns_roles={"r1": "writer"},
        ttl_seconds=600,
        is_service_account=False,
    )
    doc = {
        "org": world.org,
        "namespace": "r1",
        "source_uri": READ_URI,
        "title": "Export retries",
        "content": f"The {QUERY} retries a failed upload three times.",
    }
    r = await world.client.post(
        "/v1/knowledge.add", json=doc, headers={"Authorization": f"Bearer {owner}"}
    )
    assert r.status_code == 200, r.text[:300]
    yield world


def _agent(world: World, transport: httpx.AsyncBaseTransport | None = None) -> Agent:
    """A client of bot x in `c`, standing for one process, that requires labelled writes."""
    agent = Agent(
        world.org,
        "c",
        "label-world",
        api_key=world.bearer("x"),
        base_url=BASE_URL,
        auto_run=False,
        require_write_labels=True,
    )
    agent.transport._client._transport = transport or world.client._transport
    return agent


async def _stage_one(world: World) -> str:
    async with _agent(world) as agent:
        run_id, _ = await example.stage_one(agent, read_from="r1", query=QUERY, ledger_key=LEDGER)
    return str(run_id)


async def _summary(world: World, caller: str) -> tuple[bool, bool]:
    """Whether `caller` finds the summary in the listing of `c`, and by its search of `c`."""
    listed = await world.read_as(caller, "knowledge.list", {"namespace": "c"})
    assert listed.status_code == 200, listed.text[:300]
    search = {"namespace": "c", "query": "export retry policy summary", "top_k": 10}
    found = await world.read_as(caller, "knowledge.search", search)
    assert found.status_code == 200, found.text[:300]
    return (
        SUMMARY_URI in {row["source_uri"] for row in listed.json()["rows"]},
        SUMMARY_URI in {hit["source_uri"] for hit in found.json()["results"]},
    )


async def test_stage_one_labels_its_ledger_with_what_it_read(seeded: World) -> None:
    async with _agent(seeded) as agent:
        _, reply = await example.stage_one(agent, read_from="r1", query=QUERY, ledger_key=LEDGER)
        ledger = await agent.client.memory.get({"memory_key": LEDGER})
    assert reply["label_checked"] is True
    assert reply["input_namespaces"] == ["r1"]
    # Its reader, who reads `c` and `r1`, reads the ledger line under `c`.
    assert ledger["found"] is True and "Export retries" in str(ledger["value"])


async def test_stage_two_under_parent_run_carries_stage_one_labels(seeded: World) -> None:
    run_1 = await _stage_one(seeded)
    spy = Spy(seeded.client._transport)
    async with _agent(seeded, spy) as second:
        reply = await example.stage_two(
            second, parent_run=run_1, source_uri=SUMMARY_URI, body=SUMMARY
        )
    [begun] = spy.answers["run.begin"]
    assert begun["parent_run"] == run_1
    assert reply["label_checked"] is True
    assert reply["input_namespaces"] == ["r1"]

    # p1 reads `c` and `r1`; the minted subject reads `c` and not `r1`.
    async def p1_finds() -> bool:
        return await _summary(seeded, "p1") == (True, True)

    await eventually(p1_finds, max_wait=60, description="the summary, for a reader of c and r1")
    assert await _summary(seeded, "minted") == (False, False)


async def test_an_empty_label_after_a_read_is_refused(seeded: World) -> None:
    async with _agent(seeded) as agent:
        run_id = (await agent.client.run.begin({"goal": "publish"}))["run_id"]
        await agent.client.knowledge.search({"namespace": "r1", "query": QUERY}, run_id=run_id)
        with pytest.raises(ValidationError) as refused:
            await example.publish_unlabelled(agent, SUMMARY_URI, SUMMARY, run_id=run_id)
        got = await agent.client.knowledge.get({"source_uri": SUMMARY_URI})
    err = refused.value
    assert err.status == 422
    assert "derivation_required" in {err.code.lower(), str(err.detail.get("reason", "")).lower()}
    assert err.detail["namespaces"] == ["r1"]
    assert not got.get("found")


async def test_a_pending_label_is_retried_and_then_stored(seeded: World) -> None:
    run_1 = await _stage_one(seeded)
    pending = DerivationPendingError("the label of this write is not known yet; retry")
    pending.extra["retry_after_s"] = 1
    fault = Refusing(seeded.client._transport, "knowledge.upsert", pending)
    async with _agent(seeded, fault) as second:
        reply = await example.stage_two(
            second, parent_run=run_1, source_uri=SUMMARY_URI, body=SUMMARY
        )
    assert fault.refused == 1
    (fired_at, first_key), (next_at, next_key) = fault.attempts
    assert next_at - fired_at >= 1.0
    assert first_key and next_key == first_key
    assert reply["label_checked"] is True
    assert reply["revision"] == 1


async def test_stage_two_on_an_older_replica_stops(seeded: World) -> None:
    """No server of an older build runs here: the reply of one that drops `parent_run` is
    this server's with the field named ignored."""

    def older(begun: dict[str, Any]) -> dict[str, Any]:
        return {**begun, "parent_run": None, "ignored_args": ["parent_run"]}

    run_1 = await _stage_one(seeded)
    spy = Spy(seeded.client._transport, rewrites={"run.begin": older})
    async with _agent(seeded, spy) as second:
        with pytest.raises(NotAppliedError) as refused:
            await example.stage_two(second, parent_run=run_1, source_uri=SUMMARY_URI, body=SUMMARY)
        got = await second.client.knowledge.get({"source_uri": SUMMARY_URI})
    assert refused.value.fields == ("parent_run",)
    assert "knowledge.upsert" not in spy.ops()
    assert not got.get("found")
