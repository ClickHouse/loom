"""Mode advice on the test's own ClickHouse, through the real HTTP transport in this
process on a server that requires a token: a source read live whose legs are busy and
slow is advised to move to the copies its terms allow, a viewer reads the move without
its figures or Apply, a namespace admin reads both, a writer's mode change is refused and
leaves the advice, and the admin's change to the move's target, recorded by one audit
row, clears it without moving the daily run's clock."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._catalog import person, post
from tests.integration._catalog import served as served  # the fixture
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

UPDATE = "knowledge.source.update"
DOCUMENTS = "documents"
# Above the advice's default of fifty legs a day over its thirty-day window.
LEGS = 60 * 30


async def _source(org: str, ns: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An active page source on a person's connection, with a card, whose kind's release
    also proves its live operations, so every rung is proven."""
    from server.knowledge.app import catalog_admin, conformance
    from server.knowledge.domain.native_proof import NATIVE_PROVEN
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    proven = {**NATIVE_PROVEN, "notion": NATIVE_PROVEN["notion"] | {"live_ops"}}
    monkeypatch.setattr(conformance, "NATIVE_PROVEN", proven)

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name="wiki",
        kind="notion",
        source_id=str(uuid.uuid4()),
        credential_mode="connected",
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    await catalog_admin.insert_add_card(src, {"description": "Holds the team's pages."})
    return src


async def _slow_legs(src: Any) -> None:
    """LEGS live legs of `src`, each a distinct call cut off at the deadline."""
    from server.live.app import broker
    from server.live.domain.model import LegResult, LegStats
    from server.observability import audit

    subjects = [
        broker._subject(
            LegResult(
                id=f"leg-{n}",
                namespace=src.namespace,
                registration_id=src.source_id,
                source_name=src.name,
                engine="native",
                operation_id="search",
                credential_mode=src.credential_mode,
                state="cut_off",
                reason="deadline",
                rows=0,
                bytes=0,
                locators=(),
                params_digest=f"params-{n}",
                digest="search",
                stats=LegStats(elapsed_ms=10_000, upstream_calls=1),
            ),
            private=False,
        )
        for n in range(LEGS)
    ]
    await audit.emit_many(
        "live.leg", org=src.org, namespace=src.namespace, actor="agent", subjects=subjects
    )


async def _update(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{UPDATE}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


async def _advice(client: Any, bearer: str, org: str, ns: str) -> dict[str, Any] | None:
    r = await post(client, bearer, {"org": org, "namespace": ns, "fields": ["mode_advice"]})
    assert r.status_code == 200, r.text[:500]
    (card,) = r.json()["sources"]
    return card["mode_advice"]


async def _audited(src: Any, request_id: str) -> list[dict[str, Any]]:
    """The update audit rows the request left in the source's namespace."""
    from server.core.ch import get_client

    return await get_client().query_all(
        "SELECT row_hash FROM loom.audit_log WHERE org = {org:String}"
        " AND namespace = {ns:String} AND event_type = {event:String}"
        " AND request_id = {rid:String}",
        params={"org": src.org, "ns": src.namespace, "event": UPDATE, "rid": request_id},
    )


async def _stored_moves(src: Any) -> list[Any]:
    from server.knowledge.domain.mode_advice import parse_advice
    from server.knowledge.store import catalog as catalog_store

    rows = await catalog_store.newest_of(src.org, src.namespace, [src.source_id], ("advice",))
    advice = parse_advice(rows[(src.source_id, "advice")][1])
    assert advice is not None
    return list(advice.moves)


# Fails when busy, slow live legs give no move, the move is not cut to the terms' window,
# a viewer reads its figures or Apply, an admin lacks either, a writer's change is taken
# or clears the advice, the admin's change to the target is not audited once or leaves
# the advice, or the clear moves the daily run's clock so the namespace is advised again
# within the day.
async def test_an_admin_applies_the_advised_move_and_the_advice_clears(
    served: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import mode_advice

    org, ns = unique_org("mode-advice"), f"ma-{uuid.uuid4().hex[:8]}"
    src = await _source(org, ns, monkeypatch)
    admin, viewer = person(org, ns, "admin-a", "admin"), person(org, ns, "viewer-v", "viewer")
    at = {"org": org, "namespace": ns, "name": src.name}
    r = await _update(
        served,
        admin,
        {
            **at,
            "modes": {DOCUMENTS: {"name": "live"}},
            "terms": {"storage": "bounded", "bounded_days": 28},
        },
    )
    assert r.status_code == 200, r.text[:500]
    (data_set,) = r.json()["contract"]["data_sets"]
    assert data_set["mode"]["computed"]["name"] == "live"
    await _slow_legs(src)

    assert await mode_advice.advise_namespace(org, ns, [src]) == 1
    seen = await _advice(served, viewer, org, ns)
    assert seen is not None
    (move,) = seen["moves"]
    assert move["data_set"] == DOCUMENTS and move["current"]["name"] == "live"
    assert move["to"] == {"name": "rolling", "days": 28, "ttl_s": None}
    assert move["reasons"] == ["reads_high", "latency_over_share", "capped_by_terms"]
    assert (move["signals"], move["applicable"]) == (None, False)
    shown = await _advice(served, admin, org, ns)
    assert shown is not None
    (move,) = shown["moves"]
    assert move["applicable"] is True
    assert move["signals"]["live_calls_per_day"] >= 50
    assert move["signals"]["live_p95_share"] == pytest.approx(1.0, abs=0.05)

    writer = person(org, ns, "writer-w", "writer")
    r = await _update(served, writer, {**at, "modes": {DOCUMENTS: move["to"]}})
    assert r.status_code == 403, r.text[:500]
    assert len(await _stored_moves(src)) == 1

    r = await _update(served, admin, {**at, "modes": {DOCUMENTS: move["to"]}})
    assert r.status_code == 200, r.text[:500]
    (data_set,) = r.json()["contract"]["data_sets"]
    assert data_set["mode"]["computed"] == move["to"]
    rid = r.headers["X-Request-Id"]
    # The op's audit row is sent through the async insert queue: it lands with a flush.
    audited = await eventually(
        lambda: _audited(src, rid), max_wait=30.0, description="the update's audit row"
    )
    assert len(audited) == 1, audited
    assert await _stored_moves(src) == []
    assert await _advice(served, admin, org, ns) is None
    # The cleared generation keeps the day's clock: the next pass does not advise again.
    assert await mode_advice.advise_namespace(org, ns, [src]) is None
