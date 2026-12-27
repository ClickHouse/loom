"""Each confirmed disclosure writes one `memory.disclosed` audit row, and the target's
Disclosures list holds one row for each, with the same rows, people and items, in this
process over HTTP (`disclosure_world`)."""

from __future__ import annotations

import json

import pytest

from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    ENG,
    Disclosing,
    disclosing,
    item_id,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


async def test_the_audit_rows_are_the_disclosures_list(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    labelled = await d.labelled("audited-labelled", w.item_p)
    kept = await d.kept("audited-kept", w.item_p, w.item_q)
    await d.disclose(labelled)
    await d.disclose(kept)
    audited = [json.loads(r["subject"]) for r in await d.audit_rows()]
    r = await d.call("xd", "governance.labelled_list", {"namespace": ENG, "view": "disclosures"})
    assert r.status_code == 200, r.text
    listed = r.json()["disclosures"]

    def key(row: dict) -> tuple:
        return (row["memory_id"], row["from_memory_id"], row["person"], row["item_count"])

    assert sorted(key(a) for a in audited) == sorted(key(row) for row in listed)
    by_from = {row["from_memory_id"]: row for row in listed}
    assert [i["id"] for i in by_from[labelled]["items"]] == [item_id(w.item_p)]
    assert sorted(i["id"] for i in by_from[kept]["items"]) == sorted(
        [item_id(w.item_p), item_id(w.item_q)]
    )
    audit = await d.call(
        "admin", "audit.list", {"namespace": ENG, "event_type": "memory.disclosed"}
    )
    assert audit.status_code == 200, audit.text
    assert len(audit.json()["rows"]) == len(listed) == 2
