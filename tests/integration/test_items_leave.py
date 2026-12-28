"""Rows that read for nobody once an item of their label left Loom, in this process over HTTP
(`disclosure_world`, `publication_world`).

Bot w's two rows in `eng` carry `P`, and x keeps a row drawn from `P`. Once `P`'s document
is gone (`supersede_p`), one check of the org's label sets, as the upkeep's pass makes it,
stores their sets as gone: the worklist lists x's kept row to x, and the labelled rows to
x, an admin of `eng`, never to r, who reads `eng`. `memory.delete_unreadable` deletes each
for who may, refuses a row whose items are all still there, and answers any other caller,
and any other id, as for a missing row.

Where x writes `eng` and administers nothing (`publication_world`, l administers it): once
`P`'s source is removed the rows are served to nobody, and a disclosure's preview, a share
and a publication request answer as for a missing row, naming no item; x is listed x's
kept row and l the labelled rows, with neither their text nor `P`'s address, and each
deletes there with the `settle:` command `loom worklist --kind` prints. Once `P` is shared
again, the rows are served again and leave the listing. Once a privacy removal purged `P`
they are never served again, `P` written again at its address or not. Once x's account
left, l is listed each of x's kept rows (`kept_person_inactive`, the first counting
them), and x's rows whose item left under `label_item_gone` too, and deletes them there.
The directory's departed people are faked for that case: a deactivation is
deployment-wide, and other cases' people share x's name. The cases read the stored rows
from ClickHouse, so they skip under the Postgres authority, as `served` does; the reads
under that authority are `test_label_item_upkeep_pg.py`'s.
"""

from __future__ import annotations

import dataclasses
import shlex
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from loom import cli_worklist

from server.core.datetimes import naive_utc_now
from server.knowledge.store import sources
from server.memory.app import decision_owners, items_gone
from server.memory.store import label_item_upkeep as upkeep_store
from tests.integration import _lineage
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    ENG,
    SHADOW,
    TEXT,
    Disclosing,
    disclosing,
    per_item,
    served,
    writes,
)
from tests.integration.per_item_world import ROWS
from tests.integration.publication_world import Requesting, requesting  # noqa: F401

pytestmark = pytest.mark.asyncio

GONE = "label_item_gone"
LEFT = "kept_person_inactive"
# The text of x's second kept row: one that restates `TEXT` is merged into the first.
OTHER = "The warehouse lease ends in the spring of next year."


async def _check(d: Disclosing) -> dict[str, int]:
    """One walk of the org's label sets that carry items, as a pass of the upkeep makes it."""
    since = int(time.time())
    sets = await upkeep_store.carried_sets(d.w.org, ("", 0), upkeep_store.PAGE)
    return dict(await items_gone.check_sets(d.w.org, sets, since))


async def _listed(d: Disclosing, who: str, kind: str = GONE) -> dict[str, dict[str, Any]]:
    """The `kind` entries `who` is listed in `eng`, by memory id; the answer names no row's
    text and not `P`'s address."""
    r = await d.call(who, "namespace.worklist", {"namespace": ENG, "kinds": [kind], "limit": 100})
    assert r.status_code == 200, r.text
    for named in (TEXT, OTHER, *ROWS.values(), d.w.item_p.source_uri):
        assert named not in r.text, (who, kind)
    return {e["ref"]: e for e in r.json()["entries"] if e["kind"] == kind}


async def _delete(d: Disclosing, who: str, memory_id: str) -> dict[str, Any]:
    r = await d.call(who, "memory.delete_unreadable", {"namespace": ENG, "memory_id": memory_id})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _settle_printed(d: Disclosing, who: str, kind: str) -> list[str]:
    """Run each `settle:` command `loom worklist --kind <kind>` prints `who` in `eng`, as
    `who`; the memory ids each deleted."""
    r = await d.call(who, "namespace.worklist", {"namespace": ENG, "kinds": [kind], "limit": 100})
    assert r.status_code == 200, r.text
    deleted = []
    for line in cli_worklist.render(r.json(), kind, ["loom"], ENG, []).splitlines():
        if not line.strip().startswith("settle:"):
            continue
        words = shlex.split(line.split("settle:", 1)[1])
        assert words[:2] == ["loom", "call"], line
        namespace = words[words.index("--namespace") + 1]
        fields = dict(w.split("=", 1) for w in words[3:] if "=" in w and not w.startswith("-"))
        done = await d.call(who, words[2], {"namespace": namespace, **fields})
        assert done.status_code == 200 and done.json() == {"deleted": True}, done.text
        deleted.append(fields["memory_id"])
    return deleted


async def _served(d: Disclosing, who: str, memory_id: str) -> bool:
    """Whether `memory.get_by_id` serves `who` the row; an answer that does not names no
    item of it."""
    r = await d.call(who, "memory.get_by_id", {"memory_id": memory_id})
    assert r.status_code == 200, r.text
    found = bool(r.json()["found"])
    assert found or d.w.item_p.source_uri not in r.text, r.text
    return found


async def _remove_source(d: Disclosing) -> None:
    """Remove `P`'s source, its copies kept, as a removal that stops its syncs does."""
    src = await sources.latest_source(d.w.org, ENG, "mirrored")
    assert src is not None
    await sources.insert_source(dataclasses.replace(src, active=False))


async def _write_p_again(d: Disclosing) -> None:
    """Write `P`'s row again, live under its list, past every version of it, as a sync
    that found it shared again writes it."""
    from server.knowledge.store.documents import version_past

    w = d.w
    w.p.row = {**w.p.row, "version": version_past(w.p.row["version"]), "superseded_at": None}
    await w.store.insert("loom.documents", [w.p.row])


async def _privacy_removal(d: Disclosing) -> None:
    """A retention pass removes `P` for privacy, then the purge that follows takes it: each
    item set that held it is retired."""
    from server.knowledge.app import document_removals
    from server.knowledge.workers import document_purge

    org, mirror = d.w.org, d.w.p.mirror
    await _lineage.privacy_remove(org, mirror, d.w.p.uri)
    removed = await document_removals.removals_where(org, mirror, state="removed", limit=10)
    assert removed
    batch = await document_removals.purge_batch(org, mirror, removed, "p_items_leave")
    await document_purge._record(batch, "p_items_leave")


async def _bot_rows(d: Disclosing) -> list[str]:
    """The ids of bot w's live rows in the shadow, by key."""
    rows = await d.w.store.query_all(
        "SELECT toString(memory_id) AS id FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND memory_key IN ('pricing', 'roadmap') AND tombstoned_at IS NULL"
        " ORDER BY memory_key SETTINGS select_sequential_consistency = 1",
        {"org": d.w.org, "shadow": SHADOW},
    )
    return [str(r["id"]) for r in rows]


async def _live(d: Disclosing, memory_id: str) -> bool:
    rows = await d.w.store.query_all(
        "SELECT count() AS n FROM loom.memory FINAL WHERE org = {org:String}"
        " AND toString(memory_id) = {id:String} AND tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": d.w.org, "id": memory_id},
    )
    return int(rows[0]["n"]) > 0


async def test_the_rows_whose_item_left_are_listed_to_who_may_delete_them(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)
    assert len(labelled) == 2, labelled
    # While `P` is there, nothing is gone and no row is deleted.
    assert (await _check(d))["gone"] == 0
    assert await _listed(d, "xd") == {}
    assert await _delete(d, "xd", labelled[0]) == {"deleted": False}
    assert await _live(d, labelled[0])

    await w.supersede_p()
    found = await _check(d)
    assert found["gone"] == 2, found  # the bot rows' set and x's kept set
    # A second check stores nothing again.
    assert (await _check(d))["gone"] == 0

    listed = await _listed(d, "xd")
    assert set(listed) == {kept, *labelled}, listed
    assert (listed[kept]["state"], listed[kept]["label"]) == ("kept", "kept in your own scope")
    for memory_id in labelled:
        assert (listed[memory_id]["state"], listed[memory_id]["label"]) == ("labelled", "")
        assert listed[memory_id]["target_key"] == memory_id
    # Neither row is r's to delete: r reads `eng` and keeps nothing there.
    assert await _listed(d, "r") == {}

    assert await _delete(d, "xd", labelled[0]) == {"deleted": True}
    assert await _delete(d, "xd", kept) == {"deleted": True}
    assert not await _live(d, labelled[0]) and not await _live(d, kept)
    assert await _live(d, labelled[1])
    # A delete again finds no row.
    assert await _delete(d, "xd", kept) == {"deleted": False}
    assert set(await _listed(d, "xd")) == {labelled[1]}


async def test_memory_delete_unreadable_out_of_reach_answers_as_missing(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    """A reader of `eng` that may not delete a row is answered as for an id no row holds,
    and the row stays."""
    d, w = disclosing, disclosing.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)
    await w.supersede_p()
    await _check(d)
    missing = str(uuid.uuid4())
    for who in ("r", "l"):
        answers = [await _delete(d, who, i) for i in (kept, labelled[0], missing)]
        assert answers == [{"deleted": False}] * 3, (who, answers)
    assert await _live(d, kept) and await _live(d, labelled[0])
    # An id that is no UUID is answered the same.
    assert await _delete(d, "r", "not-a-memory-id") == {"deleted": False}


async def test_once_the_source_is_removed_the_rows_read_for_nobody_and_are_deleted_there(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)
    assert await _served(d, "xw", kept) and await _served(d, "l", labelled[0])
    missing = str(uuid.uuid4())

    await _remove_source(d)
    assert (await _check(d))["gone"] == 2  # the bot rows' set and x's kept set
    for who in ("xw", "l", "ld", "r"):
        for memory_id in (kept, *labelled):
            assert not await _served(d, who, memory_id), (who, memory_id)
    # A disclosure's preview, a share and a publication request answer as for an id no
    # row holds, and name no item.
    for memory_id, who in ((kept, "xd"), (labelled[0], "ld")):
        previews = [await d.preview(i, who=who) for i in (memory_id, missing)]
        assert [(r.status_code, r.json()) for r in previews] == [(200, previews[1].json())] * 2
        got = previews[0].json()
        assert got["updated"] is False and got.get("disclosure_preview") is None, got
        assert w.item_p.source_uri not in previews[0].text
    share = {"per_item_outcome": "labelled"}
    shares = [
        await d.call("xw", "memory.update_by_id", {"memory_id": i, **share})
        for i in (kept, missing)
    ]
    assert [(r.status_code, r.json()["updated"]) for r in shares] == [(200, False)] * 2
    requests = [await d.request(i) for i in (kept, missing)]
    assert [(r.status_code, r.json()["found"]) for r in requests] == [(200, False)] * 2
    for r in (*shares, *requests):
        assert w.item_p.source_uri not in r.text, r.text

    # x, who administers nothing, is listed x's own row; l, who administers `eng`, the
    # labelled rows, and not x's, since x has not left; r nothing.
    listed = await _listed(d, "xd")
    assert set(listed) == {kept}, listed
    assert (listed[kept]["state"], listed[kept]["label"]) == ("kept", items_gone.KEPT_FOR_YOU)
    by_admin = await _listed(d, "ld")
    assert set(by_admin) == set(labelled), by_admin
    assert {e["state"] for e in by_admin.values()} == {"labelled"}
    assert await _listed(d, "r") == {}
    # Neither may delete the other's rows.
    assert await _delete(d, "ld", kept) == {"deleted": False}
    assert await _delete(d, "xd", labelled[0]) == {"deleted": False}

    assert await _settle_printed(d, "xd", GONE) == [kept]
    assert sorted(await _settle_printed(d, "ld", GONE)) == sorted(labelled)
    for memory_id in (kept, *labelled):
        assert not await _live(d, memory_id), memory_id
    assert await _listed(d, "xd") == {} and await _listed(d, "ld") == {}


async def test_an_item_shared_again_serves_its_rows_again_and_leaves_the_listing(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)
    await w.supersede_p()
    assert (await _check(d))["gone"] == 2
    assert not await _served(d, "xw", kept) and not await _served(d, "l", labelled[0])
    assert set(await _listed(d, "xd")) == {kept}

    await _write_p_again(d)
    found = await _check(d)
    assert (found["gone"], found["back"]) == (0, 2), found
    assert await _served(d, "xw", kept)
    for memory_id in labelled:
        assert await _served(d, "l", memory_id), memory_id
    assert not await _served(d, "r", labelled[0])
    assert await _listed(d, "xd") == {} and await _listed(d, "ld") == {}
    # Its items are all there again: no delete takes it.
    assert await _delete(d, "xd", kept) == {"deleted": False}
    assert await _live(d, kept)


async def test_after_a_privacy_removal_the_rows_are_never_served_again(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)

    await _privacy_removal(d)
    assert (await _check(d))["gone"] == 2
    assert set(await _listed(d, "xd")) == {kept}
    assert set(await _listed(d, "ld")) == set(labelled)
    # The address written again serves none of them: the item sets that held `P` are
    # retired, which no list admits.
    await _write_p_again(d)
    for who in ("xw", "l", "ld"):
        for memory_id in (kept, *labelled):
            assert not await _served(d, who, memory_id), (who, memory_id)
    assert await _delete(d, "xd", kept) == {"deleted": True}


async def test_the_rows_of_a_person_who_left_are_listed_to_the_admins_who_delete_them(
    requesting: Requesting,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d, w = requesting, requesting.w
    kept = {
        await d.kept("kept-plan", w.item_p),
        await d.kept("kept-other", w.item_p, value=OTHER),
    }
    assert len(kept) == 2
    labelled = await _bot_rows(d)
    assert await _listed(d, "ld", LEFT) == {}

    since = naive_utc_now().replace(microsecond=0) - timedelta(days=3)

    async def departed(org: str) -> tuple[dict[str, datetime], bool]:
        return ({"x": since} if org == w.org else {}), False

    monkeypatch.setattr(decision_owners, "departed_people", departed)
    # Listed whether or not its items are there, each row, the first counting x's rows.
    entries = list((await _listed(d, "ld", LEFT)).values())
    assert {e["ref"] for e in entries} == kept, entries
    assert [e.get("open_count") for e in entries] == [2, None], entries
    for e in entries:
        assert (e["label"], e["state"], e["target_key"]) == ("x", "kept", e["ref"]), e
        assert datetime.fromisoformat(e["waiting_since"]).replace(tzinfo=None) == since, e
    assert await _listed(d, "r", LEFT) == {}

    await w.supersede_p()
    await _check(d)
    gone = await _listed(d, "ld")
    assert set(gone) == kept | set(labelled), gone
    assert {(gone[i]["state"], gone[i]["label"]) for i in kept} == {("kept", "x")}

    assert set(await _settle_printed(d, "ld", LEFT)) == kept
    assert await _listed(d, "ld", LEFT) == {}
    assert set(await _listed(d, "ld")) == set(labelled)
    for memory_id in kept:
        assert not await _live(d, memory_id), memory_id
