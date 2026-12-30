"""`decision.purge_orphaned` and the `decision_orphaned` worklist kind. Against a live
server: only an admin of the collection counts or purges its orphaned decisions, a caller
outside it is answered as for a namespace nobody registered, the dry run deletes nothing,
and the kind is listed to the collection's admins alone; those cases skip on a server that
does not require sign-in, where every request is one person's.

In this process, end to end (`_item_decisions`): the per-item decisions of `eng` that no
item governs any more are served to nobody, counted on one entry for the collection's
admins and served again once their copies govern them again; a dry run counts and hashes
them, a stale hash is refused, the confirmed purge marks their edges and empties their
text, and the decision cascade deletes them whole across its passes, a pass while the
mutation tables are behind tombstoning them and writing no edge. Those cases skip without
LOOM_CH_HOST, and under the Postgres authority.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest

from server.memory.domain.delete_marks import cascade_privacy_trace
from server.memory.domain.lineage import ORPHANED_CAUSE
from tests.integration import _lineage as lineage
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    CA,
    ItemDecisions,
    items,
    served,
    unmined,
)
from tests.integration._resources import unique_org
from tests.integration.per_item_world import ENG
from tests.integration.test_copy_rules_stored import needs_sign_in, ok, person, post

OP = "decision.purge_orphaned"
ORPHANED = "decision_orphaned"


def _world(base: str) -> tuple[str, str, str, str]:
    """An org with collections `a` and `b` and the name of a namespace nobody registered."""
    needs_sign_in(base)
    org, tag = unique_org("orphaned"), uuid.uuid4().hex[:6]
    a, b, nobody = f"or-a-{tag}", f"or-b-{tag}", f"or-x-{tag}"
    admin_a = person(org, [a], "admin-a", "admin")
    ok(
        base,
        admin_a,
        "memory.set",
        {"org": org, "namespace": a, "agent": "ui", "memory_key": "plan", "value": "Ship."},
    )
    return org, a, b, nobody


def _dry_run(base: str, token: str, org: str, namespace: str) -> Any:
    return post(base, token, OP, {"org": org, "namespace": namespace})


def _shown(r: Any, namespace: str) -> tuple[int, str]:
    """The status and body of an answer, its request's id and the namespace asked masked."""
    rid = r.headers.get("X-Request-ID", "")
    text = r.text.replace(rid, "<id>") if rid else r.text
    return r.status_code, text.replace(namespace, "<ns>")


def _counted_or_cascade_off(r: Any) -> None:
    """A dry run counts, or on a deployment that runs no cascade is refused before it
    counts anything."""
    if r.status_code == 409:
        assert r.json()["detail"]["reason"] == "cascade_off", r.text[:300]
        return
    assert r.status_code == 200, r.text[:300]
    answer = r.json()
    assert (answer["count"], answer["capped"], answer["queued"]) == (0, False, 0)
    assert len(answer["preview_sha256"]) == 64


def test_decision_purge_orphaned_out_of_reach_answers_as_missing(control_plane_url: str) -> None:
    """B's admin counting A's orphaned decisions is refused as for a namespace nobody
    registered; A's admin is answered, as the positive control."""
    org, a, b, nobody = _world(control_plane_url)
    admin_b = person(org, [b], "admin-b", "admin")
    theirs, absent = (
        _dry_run(control_plane_url, admin_b, org, a),
        _dry_run(control_plane_url, admin_b, org, nobody),
    )
    assert theirs.status_code == 403, theirs.text[:300]
    assert _shown(theirs, a) == _shown(absent, nobody)
    _counted_or_cascade_off(
        _dry_run(control_plane_url, person(org, [a], "admin-a", "admin"), org, a)
    )


def test_a_writer_is_refused_and_the_kind_is_listed_to_admins(control_plane_url: str) -> None:
    """A writer of the collection may not count its orphaned decisions, and its worklist
    names the kind as listed to an admin alone."""
    org, a, _, _ = _world(control_plane_url)
    writer = person(org, [a], "writer-a", "writer")
    refused = _dry_run(control_plane_url, writer, org, a)
    assert refused.status_code == 403, refused.text[:300]
    request = {"org": org, "namespace": a, "kinds": [ORPHANED]}
    # A badge counts only the kind it names. A full worklist counts all kinds.
    badge = ok(control_plane_url, writer, "namespace.worklist", {**request, "count_only": True})
    assert [(n["kind"], n["cause"], n["listing_role"]) for n in badge["not_listed"]] == [
        (ORPHANED, "role", "admin")
    ]
    assert badge["kinds"] == []
    listed = ok(control_plane_url, writer, "namespace.worklist", request)
    assert [n for n in listed["not_listed"] if n["kind"] == ORPHANED] == badge["not_listed"]
    assert not any(n["kind"] == ORPHANED for n in listed["kinds"] + listed["entries"])
    admin = person(org, [a], "admin-a", "admin")
    counted = ok(control_plane_url, admin, "namespace.worklist", request)
    assert [k["total"] for k in counted["kinds"] if k["kind"] == ORPHANED] == [0]
    assert [e for e in counted["entries"] if e["kind"] == ORPHANED] == []


async def _orphaned_listed(world: ItemDecisions) -> tuple[list[Any], list[Any]]:
    """The admin's `decision_orphaned` kind, as (total, truncated), and its entries in
    `eng`, read fresh."""
    body = {"namespace": ENG, "kinds": [ORPHANED], "fresh": True}
    listed = await world.call("admin", "namespace.worklist", body)
    kinds = [(k["total"], k["truncated"]) for k in listed["kinds"] if k["kind"] == ORPHANED]
    return kinds, [e for e in listed["entries"] if e["kind"] == ORPHANED]


async def _edges(world: ItemDecisions) -> list[dict[str, Any]]:
    """Every edge head of the mirror's decisions."""
    return await lineage.edges(world.org, namespace=world.mirror)


async def _heads(world: ItemDecisions, keys: list[str]) -> dict[str, Any]:
    """key -> the extractor's head of each of `keys` in the mirror, a tombstone included."""
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.store import memory_rows_by_identity_keys

    idents = [(world.org, world.mirror, EXTRACTOR_AGENT, "-", "-", k) for k in keys]
    found = await memory_rows_by_identity_keys(idents, sequential=True, include_tombstoned=True)
    return {row.memory_key: row for row in found.values()}


async def test_an_orphaned_decision_is_served_to_nobody_and_its_purge_deletes_it_whole(
    items: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision no item governs is served to x, whom its list named, when the
    admins' entry is not one for `eng` with its count and no decision named, when its
    copies governing it again do not serve it again, when a dry run marks anything or a
    stale hash is not refused `preview_changed`, when the purge leaves an edge unmarked or
    quoting, when a pass behind the mutation tables writes an edge or leaves a head
    served, or when the cascade's passes leave a head, or an edge not deleted, or the key
    selected."""
    from server.memory.app import decision_cascade
    from server.memory.store import decision_sources
    from server.settings import settings

    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    behind = [False]

    async def mutations_behind() -> bool:
        return behind[0]

    monkeypatch.setattr(decision_cascade.decision_purge, "mutations_behind", mutations_behind)
    held = await items.decisions()
    keys = sorted(held)
    by_id = {"memory_id": next(r["memory_id"] for r in held.values() if r["scope"] == CA)}
    assert (await items.call("x", "memory.get_by_id", by_id))["found"] is True
    assert await _orphaned_listed(items) == ([(0, False)], [])

    await items.hand_to([])
    assert (await items.call("x", "memory.get_by_id", by_id))["found"] is False
    kinds, (entry,) = await _orphaned_listed(items)
    assert kinds == [(1, False)]
    assert (entry["target_kind"], entry["target_key"], entry["agent"], entry["ref"]) == (
        "memory",
        "",
        "-",
        "",
    )
    assert (entry["state"], entry["open_count"]) == ("open", 2), entry
    assert entry["waiting_since"], entry
    shown = json.dumps(entry)
    assert not any(k in shown for k in keys) and items.a.public_uri not in shown

    await items.hand_to([items.a.uri, str(items.b["source_uri"])])
    assert (await items.call("x", "memory.get_by_id", by_id))["found"] is True
    assert (await _orphaned_listed(items))[1] == []

    await items.hand_to([])
    asked = {"namespace": ENG}
    dry = await items.call("admin", OP, asked)
    assert (dry["count"], dry["capped"], dry["queued"]) == (2, False, 0), dry
    assert {e["cause"] for e in await _edges(items)} == {""}
    stale = await items.send("admin", OP, {**asked, "preview_sha256": "0" * 64})
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["reason"] == "preview_changed"
    done = await items.call("admin", OP, {**asked, "preview_sha256": dry["preview_sha256"]})
    assert (done["count"], done["queued"]) == (2, 2), done
    marked = await _edges(items)
    assert {(e["state"], e["cause"], e["quotes"], e["speaker"]) for e in marked} == {
        ("retired", ORPHANED_CAUSE, "[]", "")
    }
    assert (await items.call("admin", OP, asked))["count"] == 0
    assert (await _orphaned_listed(items))[1] == []

    # Behind the mutation tables: phase 1 alone, with no edge written again.
    behind[0] = True
    counts = await items.cascade()
    assert (counts["privacy_retired"], counts["purge_deferred"]) == (2, 2), counts
    heads = await _heads(items, keys)
    assert {h.source_trace for h in heads.values()} == {cascade_privacy_trace(ORPHANED_CAUSE)}
    assert all(h.tombstoned_at is not None for h in heads.values()), heads
    assert {(e["memory_key"], e["version"]) for e in await _edges(items)} == {
        (e["memory_key"], e["version"]) for e in marked
    }

    behind[0] = False
    for _ in range(30):
        await items.cascade()
        if all(e["state"] == "deleted" for e in await _edges(items)):
            break
        await asyncio.sleep(0.5)
    assert {(e["state"], e["quotes"]) for e in await _edges(items)} == {("deleted", "[]")}
    assert await _heads(items, keys) == {}
    left = await decision_sources.candidates(
        items.org, items.mirror, [items.mirror], 10, rotation=0
    )
    assert left == []
