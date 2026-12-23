"""`search.query` at a record time reads the addressed namespace's documents as they were
recorded then, as `knowledge.search` with the same `known_as_of` does, and names the
sections that read only what is held now as `not_at_record_time`.

Documents are written through the ops; each instant asked lies in a second of its own
(`_quiet_instant`).
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.test_past_time_documents import (
    GIRAFFES,
    HERONS,
    _iso,
    _quiet_instant,
    _Space,
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

URI = "doc://record-time/ridge"


def _refs(hits: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [(h["source_uri"], h.get("doc_version")) for h in hits]


async def test_a_search_at_a_record_time_returns_the_passages_recorded_then(
    control_plane_url: str,
) -> None:
    """Fails when the knowledge section at a record time serves today's text, serves
    other passages than `knowledge.search` at the same time, or runs a section that
    reads only what is held now."""
    space = _Space(control_plane_url)
    await space.call("knowledge.add", source_uri=URI, content=GIRAFFES, title="ridge")
    then = await _quiet_instant()
    await space.call("knowledge.upsert", source_uri=URI, content=HERONS, title="weir")
    at = {"known_as_of": _iso(then)}
    out = await space.call(
        "search.query", query="giraffes graze ridge", min_similarity=0, coverage="full", **at
    )
    hits = out["knowledge"]["results"]
    assert [h["source_uri"] for h in hits] == [URI]
    assert "Teal giraffes" in str(hits) and "Ochre herons" not in str(out)
    legs = {leg["leg"]: leg for leg in out["coverage"]["legs"]}
    assert legs["knowledge"]["state"] == "searched"
    for name in ("profile", "conversations", "tracker"):
        assert (legs[name]["state"], legs[name]["reason"]) == ("skipped", "not_at_record_time")
    kinds = {k["kind"]: k["level"] for k in out["coverage"]["kinds"]}
    assert kinds["documents"] != "none"
    assert out["coverage"]["clock"] == "record"
    alone = await space.search("giraffes graze ridge", **at)
    assert _refs(hits) == _refs(alone["results"])


async def test_a_world_time_skips_the_documents(control_plane_url: str) -> None:
    """Fails when documents, which hold no validity time, answer an `as_of` search."""
    space = _Space(control_plane_url)
    await space.call("knowledge.add", source_uri=URI, content=GIRAFFES, title="ridge")
    then = await _quiet_instant()
    out = await space.call("search.query", query="giraffes graze ridge", as_of=_iso(then))
    legs = {leg["leg"]: leg for leg in out["coverage"]["legs"]}
    assert (legs["knowledge"]["state"], legs["knowledge"]["reason"]) == (
        "skipped",
        "not_at_record_time",
    )
    assert out["knowledge"].get("results", []) == []
