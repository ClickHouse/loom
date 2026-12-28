"""The decisions of a rolling source on the real schema, once every process keeps no
decision under a provider's terms: a decision mined from a copy of a 4-day source that
mines, then pinned by a person, is stamped by the rolling leg once the copy revision it
cites is due, and one cascade run leaves no row of it in any table of the decision purge
and no vector, while the copy is still inside its window; a decision mined from a fresher
revision is left. A pinned decision stamped once before the gate, then kept and released,
is purged at the first sweep past it. A source with a terms attestation is not rolling,
and its pinned decision stays.

A defect these fail on: a stamp before or after the revision is due, a terms cause the
cascade keeps a pinned decision for, a row or vector of the decision left in a table, a
first sweep past the gate that reads nothing because the once-a-window step was done, and
an attested source's decision stamped.

Each case sweeps its own source in-process (`rolling_sweep.sweep`) and runs the cascade on
its own namespace. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import rolling
from server.knowledge.domain.sources import KnowledgeSource, source_tag
from server.knowledge.store import documents
from server.knowledge.store import sources as sources_store
from server.memory.app import decision_cascade
from tests.integration import _lineage as lineage
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration.test_decision_purge import _ids_left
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


async def _pinned_decision(org: str, ns: str, uri: str, outcome: str) -> tuple[str, str]:
    """A decision the extractor mined from the copy at `uri`, revision 1, then pinned by a
    person: its key and memory id."""
    section = uri.rsplit("/", 2)[-2]
    key = await lineage.record_as_extractor(
        org, ns, f"knowledge:{ns}/{uri}#{section}", f"{section} plan", outcome
    )
    tags = {"_tags": [source_tag(NAME)]}
    await lineage.record_mined(org, ns, key, ns, uri, section, outcome, tags)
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
