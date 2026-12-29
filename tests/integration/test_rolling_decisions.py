"""The decisions of a rolling source on the real schema, once every process keeps no
decision under a provider's terms: a decision mined from a copy of a 4-day source that
mines, then pinned by a person, is stamped by the rolling leg once the copy revision it
cites is due, and one cascade run leaves no row of it in any table of the decision purge
and no vector, while the copy is still inside its window; a decision mined from a fresher
revision is left. A pinned decision stamped once before the gate, then kept and released,
is purged at the first sweep past it. A decision a person deleted keeps its edge, and
the first sweep once it is due and the cascade purge it. A source with a terms
attestation is not rolling, and its pinned decision stays. A decision the extractor mines
from a copy the mining worker recorded carries the end of the copy's window in its tag,
and no expiry; once the copy's next revision no longer states it, the extractor deletes
it with its edge stamped, and the cascade purges it before the first revision is due.

A defect these fail on: a stamp before or after the revision is due, a terms cause the
cascade keeps a pinned decision for, a row or vector of the decision left in a table, a
first sweep past the gate that reads nothing because the once-a-window step was done, an
edge a delete drops, leaving the decision's versions where no stamp reaches, an attested
source's decision stamped, and a mined decision's window tag that decision.record drops
as a caller's reserved tag.

Each case runs the cascade on its own namespace, after sweeping its own source in-process
(`rolling_sweep.sweep`) where it has one. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.ch import get_client
from server.knowledge.domain import rolling
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, source_tag
from server.knowledge.store import documents
from server.knowledge.store import sources as sources_store
from server.memory.app import decision_cascade
from server.memory.app.decision_extract import ExtractReport, extract_document
from server.memory.domain.decision_schema import WINDOW_TAG, window_tag
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration.test_decision_purge import _ids_left, _tombstone
from tests.integration.test_rolling_sources import NAME, _copy, _latest, _now, _sweep

WINDOW = rolling.Rolling(rolling.MINING_MIN_DAYS, True)  # a 72-hour expire age
LAUNCH = "https://docs.example.com/document/d/launch/edit"
PRICING = "https://docs.example.com/document/d/pricing/edit"


@pytest.fixture(autouse=True)
async def _stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Each case's in-process store calls, on the loop the tests share, with the decision
    cascade on."""
    from server.settings import settings

    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    async with stores():
        yield


async def _source(
    org: str, ns: str, *, state: dict[str, Any] | None = None, **fields: Any
) -> KnowledgeSource:
    """A shared Drive source registered in `ns` with `fields`, its window begun 10 days
    ago and its sync state holding `state` beside, as the registry reads it back."""
    src = KnowledgeSource(
        org=org, namespace=ns, name=NAME, kind="gdrive", source_id=str(uuid.uuid4()), **fields
    )
    await sources_store.insert_source(src)
    await sources_store.write_state(
        org,
        ns,
        NAME,
        source_id=src.source_id,
        state_value="",
        detail={rolling.SINCE_KEY: (_now() - timedelta(days=10)).isoformat(), **(state or {})},
    )
    return await _latest(org, ns)


async def _mined_decision(org: str, ns: str, uri: str, outcome: str) -> tuple[str, str]:
    """A decision the extractor mined from the copy at `uri`, revision 1: its key and
    memory id."""
    section = uri.rsplit("/", 2)[-2]
    key = await lineage.record_as_extractor(
        org, ns, f"knowledge:{ns}/{uri}#{section}", f"{section} plan", outcome
    )
    tags = {"_tags": [source_tag(NAME)]}
    await lineage.record_mined(org, ns, key, ns, uri, section, outcome, tags)
    return key, str((await lineage.rows(org, ns))[key]["memory_id"])


async def _pinned_decision(org: str, ns: str, uri: str, outcome: str) -> tuple[str, str]:
    """A decision the extractor mined from the copy at `uri`, revision 1, then pinned by a
    person: its key and memory id."""
    key, _ = await _mined_decision(org, ns, uri, outcome)
    await lineage.pin(org, ns, key)
    return key, str((await lineage.rows(org, ns))[key]["memory_id"])


def _mined(**derived: datetime) -> dict[str, Any]:
    """`rolling.MINED_KEY` as the decision mining worker records it before mining: revision
    1 of each address, derived at its time."""
    return {
        {"launch": LAUNCH, "pricing": PRICING}[name]: rolling.stored_ranges(
            [rolling.Mined(1, 1, at)]
        )
        for name, at in derived.items()
    }


async def _cascaded(org: str, ns: str, key: str) -> dict[str, Any]:
    """The cascade run on the namespace until the edge of `key` is deleted, at most 30
    times; that edge."""
    for _ in range(30):
        await lineage.projected(org, ns)
        await decision_cascade.cascade_namespace(org, ns, [ns], Counter())
        edge = next(e for e in await lineage.edges(org, namespace=ns) if e["memory_key"] == key)
        if edge["state"] == "deleted":
            break
    return edge


async def _purged(org: str, ns: str, key: str, memory_id: str) -> None:
    """The cascade purged the decision `key` under the terms cause: its edge deleted with
    no quote, and no row or vector of it in any table."""
    edge = await _cascaded(org, ns, key)
    assert (edge["state"], edge["cause"], edge["quotes"]) == ("deleted", "rolling_expired", "[]")
    assert key not in await lineage.rows(org, ns)
    assert await _ids_left(org, ns, key, [memory_id]) == {}


async def test_a_pinned_decision_of_a_mined_copy_leaves_every_table_inside_the_window() -> None:
    org, ns = unique_org("rolldec"), f"rd-{uuid.uuid4().hex[:6]}"
    now = _now()
    # Its decisions came due a few minutes ago: 42 hours after it was derived.
    derived = now - (WINDOW.expire_age - rolling.DECISION_LEAD) - timedelta(minutes=5)
    fresh = now - timedelta(hours=1)
    src = await _source(
        org,
        ns,
        kind_options={rolling.DAYS_KEY: WINDOW.days},
        mining_enabled_at=(now - timedelta(days=9)).isoformat(),
        state={rolling.MINED_KEY: _mined(launch=derived, pricing=fresh)},
    )
    await _copy(org, ns, LAUNCH, derived=derived)
    await _copy(org, ns, PRICING, derived=fresh)
    due, due_id = await _pinned_decision(org, ns, LAUNCH, "We launch in the second week.")
    later, _ = await _pinned_decision(org, ns, PRICING, "The price stays at the list price.")

    tally = await _sweep(src)
    assert (tally.decisions_marked, tally.purged_unrederived) == (1, 0)
    await _purged(org, ns, due, due_id)
    # All of it while the copy is inside its window, which the leg left in place.
    assert _now() < derived + WINDOW.expire_age
    assert await documents.get_one(org, ns, LAUNCH) is not None
    # The decision of the fresher revision is not due: its edge stays live, unstamped.
    edge = next(e for e in await lineage.edges(org, namespace=ns) if e["memory_key"] == later)
    assert (edge["state"], edge["cause"]) == ("live", "")
    assert later in await lineage.rows(org, ns)


async def test_a_decision_kept_before_the_gate_is_purged_at_the_first_sweep_past_it() -> None:
    org, ns = unique_org("rolldec"), f"rd-{uuid.uuid4().hex[:6]}"
    # Stamped once a window before the gate, then kept for the person who pinned it and
    # released once its copy stayed live: its edge is live with no cause.
    src = await _source(
        org, ns, state={rolling.DECISIONS_DONE_KEY: True, rolling.DECISIONS_HELD_KEY: []}
    )
    await _copy(org, ns, LAUNCH, derived=_now() - timedelta(hours=1))
    key, memory_id = await _pinned_decision(org, ns, LAUNCH, "We launch in the second week.")

    tally = await _sweep(src)
    assert tally.decisions_marked == 1
    await _purged(org, ns, key, memory_id)


async def test_a_decision_a_person_deleted_is_purged_once_its_copy_is_due() -> None:
    org, ns = unique_org("rolldec"), f"rd-{uuid.uuid4().hex[:6]}"
    now = _now()
    derived = now - (WINDOW.expire_age - rolling.DECISION_LEAD) - timedelta(minutes=5)
    src = await _source(
        org,
        ns,
        kind_options={rolling.DAYS_KEY: WINDOW.days},
        mining_enabled_at=(now - timedelta(days=9)).isoformat(),
        state={rolling.MINED_KEY: _mined(launch=derived)},
    )
    await _copy(org, ns, LAUNCH, derived=derived)
    key, memory_id = await _mined_decision(org, ns, LAUNCH, "We launch in the second week.")
    # Deleted by a person before the sweep: the cascade leaves its edge for the stamp.
    await _tombstone(org, ns, key)
    await decision_cascade.cascade_namespace(org, ns, [ns], Counter())
    (edge,) = await lineage.edges(org, namespace=ns)
    assert (edge["state"], edge["cause"]) == ("live", "")

    tally = await _sweep(src)
    assert tally.decisions_marked == 1
    await _purged(org, ns, key, memory_id)


async def test_an_attested_sources_pinned_decision_stays() -> None:
    org, ns = unique_org("rolldec"), f"rd-{uuid.uuid4().hex[:6]}"
    attested = {rolling.ATTESTATION_KEY: {"at": _now().isoformat(), "sha256": "0" * 64}}
    src = await _source(org, ns, kind_options=attested)
    assert rolling.rolling_of(src) is None
    await _copy(org, ns, LAUNCH, derived=_now() - timedelta(days=WINDOW.days + 1))
    key, _ = await _pinned_decision(org, ns, LAUNCH, "We launch in the second week.")

    tally = await _sweep(src)
    assert tally.decisions_marked == 0
    await lineage.projected(org, ns)
    await decision_cascade.cascade_namespace(org, ns, [ns], Counter())
    (edge,) = await lineage.edges(org, namespace=ns)
    assert (edge["state"], edge["cause"]) == ("live", "")
    assert key in await lineage.rows(org, ns)
    assert (await lineage.rows(org, ns))[key]["tombstoned_at"] is None


async def test_a_decision_mined_from_a_recorded_copy_carries_the_end_of_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each decision the extractor mines with the fake model from a copy at the revision
    the mining worker recorded carries the end of the copy's window in its reserved tag,
    which decision.record writes for the extractor alone, and no expiry: its edges' stamp
    and the cascade end it, so a stamp a hold or an older build defers past the window
    still finds every version of it."""
    from server.settings import Settings, settings

    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    org, ns = unique_org("rolldec"), f"rd-{uuid.uuid4().hex[:6]}"
    uri = "design/storage.md"
    revision = await lineage.add(org, ns, uri)
    derived = _now() - timedelta(hours=1)
    await lineage.projected(org, ns)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        report = await extract_document(
            org, ns, uri, dry_run=False, rolling_copy=rolling.Recorded.of(revision, derived, WINDOW)
        )
    assert report.error == "" and not report.refused, report
    written = sorted(r.memory_key for r in report.records if r.action == "written")
    assert len(written) == 2  # one a section of the document
    await lineage.projected(org, ns)
    rows = await get_client().query_all(
        """SELECT memory_key, tags, expires_at FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
          AND memory_type = 'decision' AND tombstoned_at IS NULL""",
        {"org": org, "ns": ns, "agent": EXTRACTOR_AGENT},
    )
    assert sorted(str(r["memory_key"]) for r in rows) == written
    ends = window_tag(derived + timedelta(days=WINDOW.days))
    for r in rows:
        assert [t for t in r["tags"] if t.startswith(WINDOW_TAG)] == [ends]
        assert r["expires_at"] is None


async def test_a_decision_a_copys_next_revision_drops_leaves_every_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision the extractor mined from a recorded copy, which the copy's next revision
    no longer states, is deleted with its edge stamped rather than dropped, and the
    cascade leaves no row of it in any table well before the first revision comes due."""
    from server.settings import Settings, settings

    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    model = v.scripted(monkeypatch)
    org, ns = unique_org("rolldec"), f"rd-{uuid.uuid4().hex[:6]}"
    uri = "design/storage.md"
    derived = _now() - timedelta(hours=1)

    async def mined(content: str) -> ExtractReport:
        revision = await v.add(org, ns, uri, content)
        await lineage.projected(org, ns)
        copy = rolling.Recorded.of(revision, derived, WINDOW)
        with pipeline_actor(SYNC_WORKER_ACTOR):
            report = await extract_document(org, ns, uri, dry_run=False, rolling_copy=copy)
        assert report.error == "" and not report.refused, report
        return report

    key = v.key()
    await mined(v.doc(v.THREE))
    memory_id = str((await lineage.rows(org, ns))[key]["memory_id"])
    model.gone = {key}
    report = await mined(v.BACKUPS)
    assert report.retired == [key], report
    (edge,) = [e for e in await lineage.edges(org, namespace=ns) if e["memory_key"] == key]
    assert (edge["state"], edge["cause"]) == ("retired", "rolling_expired")
    await _purged(org, ns, key, memory_id)
