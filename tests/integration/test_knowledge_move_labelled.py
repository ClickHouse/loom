"""knowledge.move over HTTP in `label_world`: bot x reads `col-all`, granted to everyone in
the org, under its run and upserts a document into `w`. Its label holds only that
collection's removal, so the document is stored in `w` itself, removal and all. Moving it
to `c` is refused with 422 `LABELLED_COPY_REFUSED`, which names it, and it stays in `w`
and never reaches `c` (docs/architecture/labels.md). Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tests.integration._resources import ch_client_from_env
from tests.integration.label_world import EVERYONE_COLLECTION, World
from tests.integration.label_world import world as world

pytestmark = pytest.mark.asyncio

URI = "kb://summary.md"


@pytest.fixture
def raw() -> Iterator[Any]:
    client = ch_client_from_env()
    try:
        yield client
    finally:
        client.close()


def _live(raw: Any, org: str) -> list[tuple[Any, ...]]:
    """Each live row of the document, in any namespace: where, and its label columns."""
    return list(
        raw.query(
            "SELECT namespace, reach_removed, input_namespaces, label_set_id"
            " FROM loom.documents FINAL WHERE org = {org:String}"
            " AND source_uri = {uri:String} AND superseded_at IS NULL ORDER BY namespace",
            parameters={"org": org, "uri": URI},
        ).result_rows
    )


async def test_a_document_written_from_a_read_everyone_reaches_is_not_moved(
    world: World, raw: Any
) -> None:
    run = await world.run_begin("x", "w")
    read = {"namespace": EVERYONE_COLLECTION, "agent": "label-world", "memory_key": "handbook"}
    r = await world.read_as("x", "memory.get", read, run=run)
    assert r.status_code == 200, r.text[:300]
    upsert = {"namespace": "w", "source_uri": URI, "content": "The handbook's summary."}
    await world.write_as("x", "knowledge.upsert", upsert, run=run)
    removal = f"{EVERYONE_COLLECTION}#0:everyone"
    assert _live(raw, world.org) == [("w", [removal], [], 0)]

    move = {"namespace": "w", "to_namespace": "c", "source_uris": [URI]}
    refused = await world.read_as("x", "knowledge.move", move)
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert detail["code"] == "LABELLED_COPY_REFUSED"
    assert (detail["labelled"], detail["labelled_count"]) == ([URI], 1)
    # Nothing moved: the document stays in `w` with its removal, and `c` holds no copy.
    assert _live(raw, world.org) == [("w", [removal], [], 0)]
