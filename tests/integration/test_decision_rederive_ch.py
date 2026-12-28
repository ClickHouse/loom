"""A version that loses a source but keeps another, on the real schema. The retries
decision's v1 is stated by design/a.md; v2, a change, by design/b.md, and design/c.md states
v2 again. A privacy removal of design/b.md strips v2 in the removal's pass and queues it:
while it waits it stays current with no text, served `rederiving` with c.md's quote and
never as v1, and no record or memory version holds its words. The decision_rederive worker
states it again from c.md's words under the same record id, which c.md's edge still names,
the call on the ledger under the removal, with mining switched off and every budget spent;
with the provider down past the deadline it is purged and v1 is current again, and no word
v2 held stays in a record, a memory version or an edge. A pass whose purge waits for the
mutation tables holds v2 from the worker until a later pass redacts its words. When the one
source left stating v2 is a thread of a chat source whose channel waits for the notice that
names mining, or with the removal's cap at 0, the pass purges v2 at once. Each outcome is
in the removal's counts.

A person erasure of a speaker a version quotes runs as its own case in
`test_speaker_erasure_decisions.py`.

Documents, mining, the removal, the cascade and the worker run in-process with the fleet
gates open, the model scripted for the re-derivation. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.slack import thread_address
from server.memory.domain import decision_rederive as rd
from server.memory.store import decision_rederivations as store
from tests.integration import _lineage as lineage
from tests.integration import _rederive as rx
from tests.integration import _reviews as rv
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS
# The tables that hold a decision's text; its edges hold its sources' quotes.
TEXT_TABLES = ("memory_records", "memory_record_versions", "memory_versions")
# A chat source's channel and a thread of it.
TEAM, CHANNEL = "T0ACME01", "C0000DSGN"
THREAD = thread_address(TEAM, CHANNEL, "1765700000.000100")


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, the fake model chosen on purpose, the cascade on, every live server
    past the lineage and re-derivation marks, and the worker's pass reading this org
    alone."""
    from server.core.ch import get_client

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    name = unique_org("rederive")
    rx.opened(monkeypatch, name)
    return name


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> rx.Restating:
    return rx.scripted(monkeypatch)


async def _residue(org: str, namespace: str, words: str) -> dict[str, int]:
    """Rows of the decision that still hold `words`: its records, its memory versions and
    its edges."""
    from server.core.ch import get_client

    params = {"org": org, "ns": namespace, "key": v.key(), "w": words}
    where = "org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
    out: dict[str, int] = {}
    for table, column in (
        ("memory_records", "record_json"),
        ("memory_record_versions", "record_json"),
        ("memory_versions", "value"),
        ("decision_sources", "quotes"),
    ):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM loom.{table} FINAL WHERE {where}"
            f" AND position({column}, {{w:String}}) > 0",
            params,
        )
        out[table] = int((row or {}).get("n") or 0)
    return out


def _texts(residue: dict[str, int]) -> dict[str, int]:
    """`_residue`'s counts of the tables that hold the decision's text."""
    return {t: residue[t] for t in TEXT_TABLES}


def _mining_off_and_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every source's mining switched off and its budget of the day spent, as the miner
    reads them: a re-derivation is a step of the removal and reads neither."""
    from server.knowledge.domain import mining
    from server.knowledge.store import mining_spend

    async def spent(org: str, sources: Any, day: Any) -> dict[str, float]:
        return {sid: 1e9 for _ns, sid in sources}

    monkeypatch.setattr(mining, "mines", lambda *_a, **_k: False)
    monkeypatch.setattr(mining, "switch_of", lambda *_a, **_k: False)
    monkeypatch.setattr(mining_spend, "for_day", spent)


async def _ledger(org: str, removal_id: str) -> list[Any]:
    """`cost.summary` of the re-derivation calls by removal, once the ledger holds them."""
    from server.insights.api.models_cost import CostSummaryInput
    from server.insights.app.cost import handle_cost_summary
    from server.observability.events import get_emitter

    today = utc_now().date()
    for _ in range(50):
        await get_emitter().flush_now()
        with rv.person(org, NS):
            out = await handle_cost_summary(
                CostSummaryInput(
                    org=org,
                    namespace=NS,
                    from_date=today - timedelta(days=1),
                    to_date=today,
                    operation=rd.OPERATION,
                    group_by=["source", "removal"],
                )
            )
        rows = [r for r in out.rows if r.removal == removal_id]
        if rows:
            return rows
        await asyncio.sleep(0.2)
    pytest.fail(f"no re-derivation call of {removal_id} on the ledger")


async def test_a_version_another_source_states_is_stated_again_from_its_words(
    org: str, model: rx.Restating, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the removal's pass purges v2 or leaves any of its text in a record or a
    memory version, serves v1 or a text while v2 waits, or when the worker, with mining
    switched off and every budget spent, does not state v2 again from c.md's words under
    its record id, keep it current with c.md's edge naming it, end its row `done` in the
    removal's counts, or book its call under the removal."""
    key = v.key()
    v1, v2 = await rx.stated_twice(org, NS)
    served = await v.head(org, NS, key)
    counts = await rx.removed(org, NS)
    assert counts["versions_rederiving"] == 1 and counts["versions_purged"] == 0, dict(counts)

    (row,) = await rx.rows(org, NS)
    assert (row.record_id, row.state, row.sources) == (v2, rd.PENDING, ((NS, "design/c.md"),))
    assert row.due_at > utc_now() + timedelta(hours=23)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2 and set(recs) == {v1, v2}
    stripped = recs[v2]["record"]
    assert not any(stripped.get(f) for f in ("scenario", "reasoning", "outcome")), stripped
    assert stripped["category"] == recs[v1]["record"]["category"]
    head = await v.head(org, NS, key)
    assert head.value == "" and str(head.memory_id) == str(served.memory_id)
    seen = await rv.by_id(org, NS, str(head.memory_id))
    assert seen.rederiving is True and seen.value == "" and seen.quote is not None
    assert seen.review_actions == []
    assert list(await v.edges_of(org, NS, key)) == ["design/a.md", "design/c.md"]
    # No record or memory version holds v2's words, and b.md's edge is gone; c.md's own
    # edge keeps its quote of the same words, which the worker reads.
    assert _texts(await _residue(org, NS, rx.FIVE_WORDS)) == dict.fromkeys(TEXT_TABLES, 0)

    _mining_off_and_spent(monkeypatch)
    result = await rx.run_pass()
    assert (result.done, result.errors, model.restated) == (1, [], 1)
    (row,) = await rx.rows(org, NS)
    assert (row.state, row.spent_usd) == (rd.DONE, rx.RESTATE_USD)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2 and set(recs) == {v1, v2}
    restated = recs[v2]["record"]
    assert (restated["outcome"], restated["rederived_from"]) == (rx.RESTATED, f"{NS}/design/c.md")
    assert restated["category"] == stripped["category"]
    head = await v.head(org, NS, key)
    assert head.value == v.statement(recs[v2]) and str(head.memory_id) == str(served.memory_id)
    assert v2 in (await v.edges_of(org, NS, key))["design/c.md"]["record_ids"]
    seen = await rv.by_id(org, NS, str(head.memory_id))
    assert not seen.rederiving and "confirm" in seen.review_actions
    counted = await store.receipt(org, row.removal_id)
    assert (counted.rederived, counted.purged, counted.pending) == (1, 0, 0)
    (ledger,) = await _ledger(org, row.removal_id)
    assert ledger.cost_usd == pytest.approx(rx.RESTATE_USD)
    # Ended: a further pass finds nothing to do.
    assert (await rx.run_pass()).done == 0 and model.restated == 1


async def test_a_version_not_stated_again_by_its_deadline_is_purged(
    org: str, model: rx.Restating
) -> None:
    """Fails when a failed try is not backed off with its reason, or when a version past
    its deadline is not purged with v1 current again and the removal's counts naming it,
    or leaves any word it held in a record, a memory version or an edge."""
    key = v.key()
    model.down = True
    v1, v2 = await rx.stated_twice(org, NS)
    await rx.removed(org, NS)
    result = await rx.run_pass()
    assert (result.failed, result.done) == (1, 0)
    (row,) = await rx.rows(org, NS)
    assert (row.state, row.reason, row.tries) == (rd.PENDING, rd.PROVIDER, 1)
    assert row.next_at > utc_now()

    # The deadline passes before the next try comes.
    await store.write(org, [row.moved(due_at=utc_now() - timedelta(seconds=1))])
    result = await rx.run_pass()
    assert (result.purged, result.errors, model.restated) == (1, [], 1)
    (row,) = await rx.rows(org, NS)
    assert (row.state, row.reason) == (rd.PURGED, rd.PROVIDER)
    recs = await v.records_of(org, NS, key)
    assert list(recs) == [v1] and v.active(recs) == v1
    assert (await v.head(org, NS, key)).value == v.statement(recs[v1])
    assert list(await v.edges_of(org, NS, key)) == ["design/a.md"]
    assert await _residue(org, NS, rx.FIVE_WORDS) == {
        "memory_records": 0,
        "memory_record_versions": 0,
        "memory_versions": 0,
        "decision_sources": 0,
    }
    counted = await store.receipt(org, row.removal_id)
    assert (counted.rederived, counted.purged, counted.pending) == (0, 1, 0)


async def test_a_removal_whose_purge_waits_holds_the_version_until_its_words_are_gone(
    org: str, model: rx.Restating, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the worker states v2 again before the removal's purge, which waits for
    the mutation tables, has redacted the memory versions holding b.md's words, or when
    the pass that purges after it leaves one of them: the strip changed v2's statement,
    so only the queued row still names them."""
    from server.memory.app import decision_purge

    key = v.key()
    _v1, v2 = await rx.stated_twice(org, NS)
    caught_up = decision_purge.mutations_behind

    async def behind() -> bool:
        return True

    monkeypatch.setattr(decision_purge, "mutations_behind", behind)
    counts = await rx.removed(org, NS)
    assert counts["purge_deferred"] >= 1 and counts["versions_rederiving"] == 0, dict(counts)
    (row,) = await rx.rows(org, NS)
    assert (row.record_id, row.state) == (v2, rd.PENDING) and row.scrub
    assert not row.released
    assert (await v.head(org, NS, key)).value == ""
    # Held for the purge: the worker leaves it.
    result = await rx.run_pass()
    assert (result.done, result.failed, model.restated) == (0, 0, 0)

    monkeypatch.setattr(decision_purge, "mutations_behind", caught_up)

    async def dropped() -> bool:
        return "design/b.md" not in await v.edges_of(org, NS, key)

    await rx.cascade(org, dropped, NS)
    (row,) = await rx.rows(org, NS)
    assert row.state == rd.PENDING and row.released
    result = await rx.run_pass()
    assert (result.done, result.errors, model.restated) == (1, [], 1)
    recs = await v.records_of(org, NS, key)
    assert recs[v2]["record"]["outcome"] == rx.RESTATED
    assert _texts(await _residue(org, NS, rx.STATED)) == dict.fromkeys(TEXT_TABLES, 0)


async def _chat_source(org: str, namespace: str) -> Any:
    """A registered chat source reading CHANNEL, whose members were told a notice that
    names mining."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    read_from = (utc_now() - timedelta(days=2)).replace(microsecond=0).isoformat()
    src = KnowledgeSource(
        org=org,
        namespace=namespace,
        name="eng-chat",
        kind="slack",
        source_id=str(uuid.uuid4()),
        config={"team_id": TEAM},
        items=[{"type": "channel", "id": CHANNEL, "read_from": read_from}],
        credential_enc="not-a-sealed-value",
        created_at=utc_now().replace(microsecond=0),
        active=True,
        mine_decisions=True,
    )
    await sources.insert_source(src)
    await _channel_notice(src, "named")
    return src


async def _channel_notice(src: Any, notice: str) -> None:
    """The chat source's sync state, CHANNEL's entry holding `notice`."""
    from server.knowledge.store import sources

    read_from = src.items[0]["read_from"]
    entry = {"read_from": read_from, "status": "ok", "mining_notice": notice, "name": "design"}
    await sources.write_state(
        src.org,
        src.namespace,
        src.name,
        source_id=src.source_id,
        state_value="",
        detail={"slack_config": src.config, "slack_channels": {CHANNEL: entry}},
    )


async def _restated_in_chat(src: Any) -> None:
    """A thread of the chat source stating v2 again in b.md's words, mined while its
    channel's members were told that a model reads it."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.knowledge.domain.sources import source_tag

    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=src.org,
            namespace=src.namespace,
            source_uri=THREAD,
            content=v.doc(v.FIVE),
            tags=[source_tag(src.name)],
            metadata={"source_name": src.name},
        )
    )
    assert out.written, out
    report = await lineage.extract(src.org, src.namespace, THREAD)
    await v.edges_settled(src.org)
    assert v.action(report, v.key()) == "restated", report.records
    # The removal's pass finds the source by the name the thread's edge holds.
    edge = (await v.edges_of(src.org, src.namespace, v.key()))[THREAD]
    assert edge["source_name"] == src.name, edge


async def test_a_version_whose_remaining_chat_waits_for_its_notice_is_purged_in_the_pass(
    org: str, model: rx.Restating
) -> None:
    """Fails when the removal's pass queues v2 while the one source left stating it is a
    thread of a registered chat source whose channel waits for the notice that names
    mining, instead of purging it at once with reason `notice` in the removal's counts."""
    src = await _chat_source(org, NS)
    v1, _v2 = await rx.changed(org, NS)
    await _restated_in_chat(src)
    await _channel_notice(src, "pending")
    counts = await rx.removed(org, NS)
    assert counts["versions_purged"] == 1 and counts["versions_rederiving"] == 0, dict(counts)
    (row,) = await rx.rows(org, NS)
    assert (row.state, row.reason) == (rd.PURGED, rd.NOTICE)
    recs = await v.records_of(org, NS, v.key())
    assert list(recs) == [v1] and v.active(recs) == v1
    counted = await store.receipt(org, row.removal_id)
    assert (counted.rederived, counted.purged, counted.pending) == (0, 1, 0)
    assert model.restated == 0


async def test_a_version_past_the_removal_s_cap_is_purged_in_the_pass(
    org: str, model: rx.Restating, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the removal's pass queues v2 while the removal's cap is 0, instead of
    purging it at once with reason `removal_cap` in the removal's counts."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 0)
    v1, _v2 = await rx.stated_twice(org, NS)
    counts = await rx.removed(org, NS)
    assert counts["versions_purged"] == 1 and counts["versions_rederiving"] == 0, dict(counts)
    (row,) = await rx.rows(org, NS)
    assert (row.state, row.reason) == (rd.PURGED, rd.REMOVAL_CAP)
    recs = await v.records_of(org, NS, v.key())
    assert list(recs) == [v1] and v.active(recs) == v1
    counted = await store.receipt(org, row.removal_id)
    assert (counted.rederived, counted.purged, counted.pending) == (0, 1, 0)
    assert model.restated == 0
