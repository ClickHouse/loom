"""A kept row whose label also carries the person entry of a read made for x alone, in this
process over HTTP (`publication_world`): x's label view offers neither its disclosure nor a
publication request, the disclosure's preview and `memory.publish_request` are refused
`audience_person_entry`, naming no item, and no request is stored, so no holder reads it.
"""

from __future__ import annotations

import pytest

from server.auth import namespace_labels
from server.core.errors import AUDIENCE_PERSON_ENTRY_TEXT
from server.core.label_scope import label_identity
from server.memory.store import label_sets
from tests.integration.publication_world import (  # noqa: F401 — fixture reuse
    SHADOW,
    Requesting,
    detail,
    kept_entries,
    per_item,
    requesting,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# The person entry a bot's read made for x alone puts on what it writes.
FOR_X = "user:x/sa:w"


async def _with_entry_for_x(d: Requesting, key: str) -> None:
    """x's kept row of `key` stored again a version up, its label also carrying the person
    entry of a read made for x (`FOR_X`), its label set stored first under its own id, as a
    write stores it."""
    w = d.w
    (head,) = [h for h in await d.writes.heads(key) if kept_entries(h["entries"])]
    item_set = int(head["item_set_id"])
    entries = tuple(sorted({*head["entries"], FOR_X}))
    label = label_identity(entries, item_set)
    await label_sets.insert_set(
        w.org, SHADOW, label, entries, actor="x", held=None, item_set_id=item_set, item_count=1
    )
    # The filter sits in a subquery: beside the REPLACE, the columns name their aliases.
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " {label:UInt64} AS label_set_id, {entries:Array(String)} AS input_namespaces)"
        " FROM (SELECT * FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {shadow:String} AND memory_key = {key:String}"
        " AND tombstoned_at IS NULL)",
        {"org": w.org, "shadow": SHADOW, "key": key, "label": label, "entries": list(entries)},
    )
    namespace_labels.drop_shadow_sets(w.org, SHADOW)


async def test_a_row_with_an_audience_person_entry_is_neither_disclosed_nor_requested(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    await _with_entry_for_x(d, "kept-plan")
    got = await d.read("xw", memory_id)
    assert got["found"], got
    label = got["label"] or {}
    assert not label.get("can_disclose") and not label.get("can_request_publication"), label

    preview = await d.preview(memory_id, who="xd")
    assert (preview.status_code, detail(preview)["reason"]) == (422, "audience_person_entry")
    assert w.item_p.source_uri not in preview.text
    for dry_run in (True, False):
        r = await d.request(memory_id, dry_run=dry_run)
        assert (r.status_code, detail(r)["reason"]) == (422, "audience_person_entry"), r.text
        assert AUDIENCE_PERSON_ENTRY_TEXT in r.text and w.item_p.source_uri not in r.text
    assert await d.stored() == []
    assert not (await d.read("ld", memory_id))["found"]
    assert await d.requests_view() == []
