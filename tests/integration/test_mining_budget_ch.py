"""A source's daily decision mining budget and its mining options on the real schema.

In-process, the store's statements: a source's spend of the day sums every row the
SummingMergeTree holds for it, a kind the budget does not count left out, and a turn's
budget reads it; a spent budget queues every ripe pending row of the source and queues
again a row queued while it was paused, and no other, the queued rows count in
`queued_counts` and in `counts` (with when the oldest was queued, which the alert's count
reads), a pass's choice leaves out the queued rows of a source with nothing left, and a
changed selection makes the rows it skipped pending again. The worker's facet read skips
the document holding a value an exclusion rule lists, and no other, and leaves one whose
derivation record is not current at its revision waiting for its facets; the pass counts a
source queued for its budget past `knowledge_mining_queue_alert_days` while that budget is
spent and until its rows mine, and never one with budget left or a paused one. A mined
document's model calls book to its source in `cost.summary` grouped by source, as the
Health section reads them.

Over HTTP, as a namespace admin: `knowledge.source.update` patches the stored options,
refuses a field both sent and reset and an empty exclusion list with the reset hint;
`knowledge.source.list` reports the source's queued documents beside its pending ones,
and a search's coverage lists them on the source's entry. The count of sources queued
past the alert days is the pass's (tests/unit/test_mining_budget.py).

A defect these fail on: a sum read from one part only, a spend kind the budget does not
count held against it, a queue that rewrites a row not yet ripe or skipped, a column a
REPLACE shadows in the filter, an age read from the said time, a facet rule read against
another field, an update that drops a stored option, a mined document's spend booked to
no source.

Runs under the ClickHouse authority. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.store.decision_mining import MiningRow
from tests.integration._eventually import eventually
from tests.integration._payloads import _post
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, put_source

NS = "team-mining"
NAME = "design-decks"
# A terms attestation: the Drive source is not rolling, so it may mine.
ATTESTED = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}


@pytest.fixture
async def connected() -> AsyncIterator[None]:
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _row(source_id: str, uri: str, state: str, reason: str = "", **kw: Any) -> MiningRow:
    now = datetime.now(UTC)
    return MiningRow(
        namespace=NS,
        source_id=source_id,
        doc_namespace=NS,
        source_uri=uri,
        revision="r1",
        origin="document",
        # Said long ago, as a backlog's documents are: the queue's age is not theirs.
        said_at=now - timedelta(days=40),
        ripe_at=kw.pop("ripe_at", now - timedelta(hours=1)),
        state=state,
        reason=reason,
        version=time.time_ns(),
    )


def _register(ch_client: Any, org: str, source_id: str) -> None:
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": NS,
            "name": NAME,
            "source_id": source_id,
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "options_json": json.dumps({"kind_options": ATTESTED}),
            "credential_enc": "not-a-sealed-value",
            "created_by": "alice",
            "active": True,
        },
    )


@pytest.mark.asyncio
async def test_a_source_s_spend_of_the_day_sums_its_mining_and_lineage_rows(
    control_plane_url: str, connected: None
) -> None:
    from server.knowledge.app import mining_budget
    from server.knowledge.app.mining_budget import TurnBudget
    from server.knowledge.store import mining_spend

    org, sid = unique_org("mspend"), str(uuid.uuid4())
    now = datetime.now(UTC)
    day = now.date()
    await mining_spend.add(
        org, NS, sid, day, {mining_spend.MINING: (0.5, 2), mining_spend.LINEAGE: (0.25, 1)}
    )
    await mining_spend.add(org, NS, sid, day, {mining_spend.MINING: (0.25, 1)})
    await mining_spend.add(org, NS, sid, day, {"uncounted": (9.0, 4)})
    await mining_spend.add(org, NS, sid, day - timedelta(days=1), {mining_spend.MINING: (3.0, 1)})
    assert await mining_spend.for_day(org, [(NS, sid)], day) == {sid: pytest.approx(1.0)}
    turn = await TurnBudget.open(org, NS, sid, 1.5, now)
    assert turn.left().left_usd == pytest.approx(0.5)
    assert (await TurnBudget.open(org, NS, sid, 1.0, now)).left().reason == "budget"
    other = str(uuid.uuid4())
    spent = await mining_budget.spent(org, [(NS, sid, 1.0), (NS, other, 1.0)], now)
    assert spent == {sid}


@pytest.mark.asyncio
async def test_a_spent_budget_queues_the_ripe_pending_rows_alone(
    control_plane_url: str, connected: None
) -> None:
    from server.knowledge.store import decision_mining as store

    org, sid = unique_org("mqueue"), str(uuid.uuid4())
    now = datetime.now(UTC)
    await store.write(
        org,
        [
            _row(sid, "u1", "pending"),
            _row(sid, "u2", "pending"),
            _row(sid, "u3", "pending", ripe_at=now + timedelta(days=1)),
            _row(sid, "u4", "skipped", "not_selected"),
            _row(sid, "u5", "skipped", "machine_authored"),
            # Queued while the source was paused: queued again for the spent budget.
            _row(sid, "u6", "queued", "paused"),
        ],
    )
    before = time.time_ns()
    await store.queue_ripe(org, sid, now, "budget", time.time_ns())
    keys = [(sid, NS, f"u{i}") for i in range(1, 7)]
    rows = await store.rows_of(org, keys)
    assert {k[2]: (r.state, r.reason) for k, r in rows.items()} == {
        "u1": ("queued", "budget"),
        "u2": ("queued", "budget"),
        "u3": ("pending", ""),
        "u4": ("skipped", "not_selected"),
        "u5": ("skipped", "machine_authored"),
        "u6": ("queued", "budget"),
    }
    assert await store.queued_counts(org, [sid]) == {sid: 3}
    counts = (await store.counts(org, [sid]))[sid]
    assert (counts.pending, counts.queued, counts.reason) == (4, 3, "budget")
    # When they were queued for the budget, not when they were said or paused: the
    # alert's age starts there.
    assert before <= counts.queued_since <= time.time_ns()
    # A source with nothing left has its queued rows left unchosen; its others are not.
    later = now + timedelta(days=2)
    assert {r.source_uri for r in await store.ripe_batch(org, [sid], later, 10)} == {
        "u1",
        "u2",
        "u3",
        "u6",
    }
    assert [r.source_uri for r in await store.ripe_batch(org, [sid], later, 10, spent=[sid])] == [
        "u3"
    ]
    # A changed selection reopens what it skipped, and nothing else.
    await store.reopen(org, sid, ["not_selected", "excluded"], time.time_ns())
    rows = await store.rows_of(org, keys[3:5])
    assert {k[2]: (r.state, r.reason) for k, r in rows.items()} == {
        "u4": ("pending", ""),
        "u5": ("skipped", "machine_authored"),
    }


@pytest.mark.asyncio
async def test_a_facet_rule_skips_the_document_holding_its_value_and_no_other(
    control_plane_url: str, connected: None
) -> None:
    """On the real schema: the facet values the worker reads for the chosen rows
    (`document_facets.items_facets`, the rule's field alone) skip the document holding a
    value the rule lists, `excluded`, and leave the one holding another value and the one
    holding none to be mined. A document whose derivation record reads `pending` waits
    (`facets_pending`) whatever facet rows it holds."""
    from server.knowledge.app import decision_mining as dm
    from server.knowledge.app.mining_budget import TurnBudget
    from server.knowledge.domain.facets import FacetValue
    from server.knowledge.domain.item_links import DerivationCounts, ItemRef, Writer
    from server.knowledge.domain.source_controls import MiningOptions
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.store import decision_mining as store
    from server.knowledge.store import document_facets
    from server.knowledge.store import item_links as links_store

    org, sid = unique_org("mfacet"), str(uuid.uuid4())
    rows = [_row(sid, f"gdrive://f{i}", "pending") for i in range(4)]
    await store.write(org, rows)
    writer = Writer(actor=SYNC_WORKER_ACTOR, source_class="derived")
    await links_store.insert_derivations(
        [
            links_store.derivation_row(
                ItemRef(org, NS, r.source_uri, 1, NAME),
                writer,
                content_sha256="cd" * 32,
                profile_version=1,
                profile_digest="d",
                # f3's derive at its revision failed: what it holds is not known
                state="pending" if r.source_uri == "gdrive://f3" else "current",
                counts=DerivationCounts(),
                version=time.time_ns(),
            )
            for r in rows
        ]
    )
    await document_facets.insert_facets(
        [
            document_facets.facet_row(
                ItemRef(org, NS, uri, 1, NAME),
                writer,
                FacetValue(field, value, "keyword"),
                version=time.time_ns(),
            )
            for uri, field, value in (
                ("gdrive://f0", "status", "draft"),
                ("gdrive://f1", "status", "final"),
                ("gdrive://f1", "team", "draft"),  # the value, under another field
                ("gdrive://f3", "status", "final"),  # an older revision's, maybe
            )
        ]
    )
    rule = {"exclude": [{"facet": "status", "values": ["draft"]}]}
    src = KnowledgeSource(org=org, namespace=NS, name=NAME, kind="gdrive", source_id=sid)
    m = dm.Mining(src, 0, MiningOptions.parse(json.dumps(rule)))
    head: Any = {"tags": [], "revision": 1}
    heads = {(NS, r.source_uri): head for r in rows}
    facets = await dm._facets(org, [m], {sid: rows}, heads)
    budget = TurnBudget(org, NS, sid, 1.0, datetime.now(UTC).date(), 0.0)
    turn = dm._Turn(m, None, budget, facets, None)
    assert [turn.not_mined(r, head) for r in rows] == ["excluded", "", "", "facets_pending"]
    result = dm.MiningPassResult()
    for r in rows:
        if turn.not_mined(r, head):
            assert await dm._settled(turn, r, head, "r2", result)
    stored = await store.rows_of(org, [r.key for r in rows])
    assert {k[2]: (r.state, r.reason) for k, r in stored.items()} == {
        "gdrive://f0": ("skipped", "excluded"),
        "gdrive://f1": ("pending", ""),
        "gdrive://f2": ("pending", ""),
        "gdrive://f3": ("waiting", "facets_pending"),
    }
    assert (result.left_out, result.waiting) == (1, 1)


@pytest.mark.asyncio
async def test_a_source_queued_past_the_alert_days_is_counted_until_its_rows_mine(
    control_plane_url: str, connected: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's count read on the real schema: a source whose document a spent budget
    queued counts once the clock is past `knowledge_mining_queue_alert_days`, not before,
    only on a day whose budget is spent, never while it is paused, and no more once the
    document is mined."""
    from server.knowledge.app import decision_mining as dm
    from server.knowledge.app import mining_budget
    from server.knowledge.domain.source_controls import MiningOptions
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import decision_mining as store
    from server.knowledge.store import mining_spend
    from server.observability import metrics_gauges
    from server.settings import settings

    org, sid = unique_org("malert"), str(uuid.uuid4())
    await store.write(org, [_row(sid, "q1", "pending")])
    await store.queue_ripe(org, sid, datetime.now(UTC), "budget", time.time_ns())
    src = KnowledgeSource(org=org, namespace=NS, name=NAME, kind="gdrive", source_id=sid)
    mines = dm.Mining(src, 0, options=MiningOptions.parse('{"daily_budget_usd": 1}'))
    paused = dm.Mining(src, 0, options=MiningOptions.parse('{"daily_budget_usd": 0}'))
    published: list[int] = []

    async def past(m: dm.Mining = mines) -> int:
        await dm._count_queued_past([(org, [m])], dm.MiningPassResult())
        return published[-1]

    async def spend_the_day() -> None:
        day = mining_budget.utc_day(dm.utc_now())
        await mining_spend.add(org, NS, sid, day, {mining_spend.MINING: (1.0, 1)})

    monkeypatch.setattr(metrics_gauges, "set_decision_mining_queued_past", published.append)
    await spend_the_day()
    assert await past() == 0  # spent, and queued for less than the alert days
    later = timedelta(days=settings.knowledge_mining_queue_alert_days, hours=1)
    monkeypatch.setattr(dm, "utc_now", lambda: datetime.now(UTC) + later)
    assert await past() == 0  # a day with budget left chooses its queued rows
    await spend_the_day()
    assert await past() == 1
    assert await past(paused) == 0
    [row] = (await store.rows_of(org, [(sid, NS, "q1")])).values()
    mined = dataclasses.replace(row, state="mined", reason="", version=time.time_ns())
    await store.write(org, [mined])
    assert await past() == 0


@pytest.mark.asyncio
async def test_a_mined_document_s_calls_book_to_its_source(
    control_plane_url: str,
    ch_client: Any,
    connected: None,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One document mined as the worker mines it, inside its source's turn: the ledger
    row its model calls write carries the source, so the summary of the worker's rows by
    source books them to it under the registry's name."""
    from server.core import source_context
    from server.erasure.app import speaker_saga
    from server.knowledge.app import decision_mining as dm
    from server.knowledge.domain.sources import KnowledgeSource
    from server.memory.app import decision_extract
    from server.memory.app.decision_extract import ExtractReport
    from server.observability import cost_accumulator, events

    org, sid = unique_org("mbook"), str(uuid.uuid4())
    _register(ch_client, org, sid)

    async def extract(org: str, ns: str, uri: str, **_: Any) -> ExtractReport:
        cost_accumulator.report_charge("acme-model", 0.125)
        return ExtractReport(uri, False)

    async def after_mined(*_: Any) -> None:
        return None

    monkeypatch.setattr(decision_extract, "extract_document", extract)
    monkeypatch.setattr(speaker_saga, "after_mined", after_mined)
    src = KnowledgeSource(org=org, namespace=NS, name=NAME, kind="gdrive", source_id=sid)
    spend = dm._Spend()
    with source_context.for_source(sid, operation=f"worker.{dm.WORKER}"):
        await dm._mine_one(
            src, NS, "gdrive://f1", time.monotonic() + 60, lambda: True, spend, window=None
        )
    await events.get_emitter().flush_now()
    assert (spend.usd, spend.calls) == (pytest.approx(0.125), 1)

    today = datetime.now(UTC).date()
    token = mint_test_token(org=org, namespaces=[NS], roles=["viewer"], subject="vic")
    out = _post(
        control_plane_url,
        token,
        "cost.summary",
        {
            "org": org,
            "namespace": NS,
            "from_date": (today - timedelta(days=1)).isoformat(),
            "to_date": today.isoformat(),
            "operation": f"worker.{dm.WORKER}",
            "group_by": ["source"],
        },
    )
    assert out.status_code == 200, out.text
    [row] = out.json()["rows"]
    assert (row["source"], row["source_name"], row["ops"]) == (sid, NAME, 1)
    assert row["cost_usd"] == pytest.approx(0.125)


@pytest.mark.asyncio
async def test_an_update_patches_the_options_and_the_list_and_coverage_count_the_queued(
    control_plane_url: str, ch_client: Any, connected: None, mint_test_token: Any
) -> None:
    from server.knowledge.app import decision_mining as dm
    from server.knowledge.domain.source_controls import MiningOptions
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import decision_mining as store
    from server.knowledge.store import source_controls

    org, sid = unique_org("mopts"), str(uuid.uuid4())
    _register(ch_client, org, sid)
    # Before any call: the first search of the namespace reads its sources and keeps them.
    await store.write(org, [_row(sid, "q1", "queued", "budget"), _row(sid, "q2", "pending")])
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="ana@acme.com")
    key = {"org": org, "namespace": NS, "name": NAME}

    def update(mining: dict[str, Any]) -> Any:
        return _post(control_plane_url, admin, "knowledge.source.update", {**key, "mining": mining})

    async def stored() -> dict[str, Any]:
        row = (await source_controls.read_controls(org, NS, [NAME]))[NAME]
        return json.loads(row["mining_json"])

    out = update({"daily_budget_usd": 5})
    assert out.status_code == 200, out.text
    rules = [{"facet": "status", "values": ["draft"]}]
    out = update({"quiet_period_s": 600, "exclude": rules})
    assert out.status_code == 200, out.text
    assert await stored() == {"daily_budget_usd": 5.0, "quiet_period_s": 600, "exclude": rules}
    out = update({"exclude": rules, "reset": ["exclude"]})
    assert out.status_code == 422, out.text
    assert out.json()["detail"]["reason"] == "mining_reset_conflict"
    out = update({"exclude": []})
    assert out.status_code == 422, out.text
    assert 'reset: [\\"exclude\\"]' in out.text or 'reset: ["exclude"]' in out.text
    out = update({"reset": ["exclude"]})
    assert out.status_code == 200, out.text
    assert await stored() == {"daily_budget_usd": 5.0, "quiet_period_s": 600}

    # A listing serves the counts the worker's last pass kept.
    source = KnowledgeSource(org=org, namespace=NS, name=NAME, kind="gdrive", source_id=sid)
    kept = dm.MiningPassResult()
    await dm.keep_counts(org, [dm.Mining(source, 0, MiningOptions())], kept)
    assert kept.errors == []
    listed = _post(control_plane_url, admin, "knowledge.source.list", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text
    [entry] = [s for s in listed.json()["sources"] if s["name"] == NAME]
    assert (entry["sync"]["mining_queued"], entry["sync"]["pending_extract"]) == (1, 2)
    assert entry["sync"]["extract_error"] == "budget"

    # The first search starts the count. A later search serves it.
    async def counted() -> int | None:
        searched = _post(
            control_plane_url,
            admin,
            "knowledge.search",
            {"org": org, "namespace": NS, "query": "kiln firing", "coverage": "full"},
        )
        assert searched.status_code == 200, searched.text
        [covered] = [s for s in searched.json()["coverage"]["sources"] if s["name"] == NAME]
        return covered.get("mining_queued")

    assert await eventually(counted, description="the source's queued mining count") == 1
