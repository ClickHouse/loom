"""Each confirmed disclosure writes one `memory.disclosed` audit row, and the target's
Disclosures list holds one row for each, with the same rows, people and items; a new
write's own receipt names none of its `derived_from` references. In this process over HTTP
(`disclosure_world`)."""

from __future__ import annotations

import json

import pytest

from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    TEXT,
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


async def test_a_new_writes_receipt_names_no_item_it_cites(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    """r, whom no item's list names, lists the `memory.set` receipt of a new write's
    disclosure that cites P in `derived_from`, and no row r lists names P."""
    d, w = disclosing, disclosing.w
    await d.writes.read(w.item_p)
    cited = [item_id(w.item_p)]
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "cited-note",
        "value": TEXT,
        "derived_from": cited,
        "disclosure": {"target": ENG},
        "dry_run": True,
    }
    r = await d.call("xd", "memory.set", body)
    assert r.status_code == 200, r.text
    preview = r.json()["disclosure_preview"]
    assert preview["items"] == cited
    confirm = {
        **{k: v for k, v in body.items() if k != "dry_run"},
        "disclosure": {"target": ENG, "disclose_items": preview["items"]},
        "preview_sha256": preview["preview_sha256"],
    }
    done = await d.call("xd", "memory.set", confirm)
    assert done.status_code == 200, done.text
    listed = await d.call("r", "audit.list", {"namespace": ENG})
    assert listed.status_code == 200, listed.text
    subjects = [json.loads(row["subject"]) for row in listed.json()["rows"]]
    assert any(s.get("memory_key") == "cited-note" for s in subjects), subjects
    assert "knowledge:" not in json.dumps(subjects)
