"""U25, gaps are said: each reason an answer is incomplete is named in its coverage."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.integration._resources import ch_client_from_env
from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    covered,
    gap_reasons,
    level,
    said,
)

HELD, ORPHAN = "sagres-light", "sagres-horn"
LIGHT = "the lighthouse at Sagres flashes every five seconds"
HORN = "the foghorn at Sagres sounds twice a minute"
LOUDER = "the foghorn at Sagres sounds four times a minute"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    first = await store.set(place, HELD, LIGHT)
    await store.set(place, ORPHAN, HORN)
    orphan = await store.set(place, ORPHAN, LOUDER)
    # A head whose history row is missing: what a write cut off between the two leaves.
    client = ch_client_from_env()
    try:
        client.command(
            "DELETE FROM loom.memory_versions WHERE org = {org:String}"
            " AND namespace = {ns:String} AND memory_key = {key:String}"
            " AND version = {version:UInt64}",
            parameters={
                "org": store.org,
                "ns": place.namespace,
                "key": ORPHAN,
                "version": orphan["version"],
            },
            settings={"lightweight_deletes_sync": 2},
        )
    finally:
        client.close()
    return {
        "early": store.t0 - timedelta(hours=1),
        "k": first["recorded_at"],
        "k_orphan": orphan["recorded_at"],
    }


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    early = await store.exact(place, HELD, None, facts["early"])
    assert (early["found"], said(early)) == (False, "no_recorded_assertion"), early
    assert "before_retained_history" in gap_reasons(early) and not covered(early)["complete"]
    listed = await store.ok("memory.list", **store.scope(place), known_as_of=facts["early"])
    assert listed["entries"] == [] and "before_retained_history" in gap_reasons(listed), listed
    never = await store.exact(place, "never-held", None, facts["k"])
    assert said(never) == "no_recorded_assertion" and gap_reasons(never) == set(), never
    assert covered(never)["precision"]["settled"] is True
    # Inside the settle window a write may still land, so nothing is not yet an answer.
    recent = await store.get(place, "never-held", None, datetime.now(UTC))
    assert (recent["found"], recent["verdict"]) == (False, "pending"), recent
    assert covered(recent)["precision"]["settled"] is False and not covered(recent)["complete"]
    assert "pending" in gap_reasons(recent)
    orphan = await store.get(place, ORPHAN, None, facts["k_orphan"])
    assert (orphan["found"], orphan["verdict"], orphan["value"]) == (False, "pending", None), orphan
    still = await store.ok("memory.list", **store.scope(place), known_as_of=facts["k_orphan"])
    assert [e["memory_key"] for e in still["entries"]] == [HELD], still
    assert "pending" in gap_reasons(still) and not covered(still)["complete"], still
    when = ["--known-as-of", facts["early"].isoformat()]
    printed = await store.cli("coverage", *when, namespace=place.namespace)
    assert "before_retained_history" in gap_reasons(printed), printed
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    early = await store.search(place, LIGHT, None, facts["early"])
    assert early["hits"] == [] and "before_retained_history" in gap_reasons(early), early
    orphan = await store.search(place, HORN, None, facts["k_orphan"])
    assert ORPHAN not in [hit["memory_key"] for hit in orphan["hits"]], orphan
    assert LOUDER not in str(orphan), orphan
    assert "pending" in gap_reasons(orphan) and not covered(orphan)["complete"], orphan
    await store.found(place, HELD, [facts["k"]])
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    out = await store.ask(place, LIGHT, None, facts["early"])
    assert (out["abstain"], out["results"], out["source"]) == (True, [], "abstained"), out
    assert "before_retained_history" in gap_reasons(out), out
    return {}


async def _graph(store: Store, place: Place, facts: dict[str, Any]) -> World:
    out = await store.ok("facts.list", namespace=place.namespace, as_of=store.at(-1))
    assert level(out, "graph") == "today_only" and "todays" in gap_reasons(out), out
    return {}


SCENARIO = Scenario(
    id="U25",
    title="gaps are said",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask, "graph": _graph},
    commands=frozenset({"coverage"}),
)
