"""A namespace snapshot, restore and rollback over rows that carry restricted items, in
this process over HTTP (`per_item_writes`).

`eng~derived` holds bot w's rows `pricing` and `roadmap`, labelled with `r1` and carrying
the item set of `P`, whose list names x and l, and x's `kept-note`, kept for x after x read
`P`; `eng` holds the admin's `plain-note`. The admin token is no person on `P`'s list, x
administers `eng`, and r reads `eng` and `r1` but not `P`.

Defects these fail on: a snapshot that hands an admin rows its items refuse, counts no kept
row it leaves out, or names an item in its audit tail; a payload whose per-item rows lose
their items or kept entry; a restore that serves a stripped row to a reader its version's
items refuse, loses a sealed row's entries once its version is gone, attributes a verified
row to the restorer's reads, serves a restorer the items refuse what it restored, lets
another org's readers read a row whose items that org does not hold, writes a row only
another person reads or a decision's row its label stores apart, or leaves an unverified
one unlabelled; and a rollback that brings back a labelled or kept version without its
entries, or one whose item is gone to any reader.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from server.core import secrets_at_rest
from server.core.datetimes import naive_utc_now
from server.memory.app.namespace_rollback import drain_passes
from server.settings import settings
from tests.integration._resources import grant_rows, unique_org
from tests.integration.per_item_world import add_people
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    SESSION,
    SHADOW,
    Writes,
    administer,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

TEXT = "The list price rises four percent next quarter."
PER_ITEM_ROWS = {"pricing", "roadmap", "kept-note"}


@pytest_asyncio.fixture
async def team(writes: Writes, mint_test_token: Any) -> Writes:  # noqa: F811
    """The rows above, x's admin grant on `eng` and x's admin token (`xa`) of the sign-in
    session whose writer identity key holds x's read of `P`."""
    w = writes.w
    await writes.read(w.item_p)
    kept = await writes.ok("kept-note", TEXT)
    assert kept["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, kept
    plain = {"namespace": ENG, "agent": AGENT, "memory_key": "plain-note", "value": "Ship it."}
    # Content from outside Loom: a bot's write names its derivation.
    plain["labels"] = []
    await w.ok("admin", "memory.set", plain)
    await administer(w, mint_test_token, "x", SESSION)
    return writes


def _per_item_entry(answer: dict[str, Any]) -> dict[str, Any]:
    (entry,) = [a for a in answer["applied"] if a["field"] == "include_per_item"]
    return dict(entry)


def _sealing_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the server a sealing root when it has none, so a case's seal checks always run.
    No stored value is sealed under the new root: the snapshot a case takes next is the
    first."""
    if not secrets_at_rest.configured():
        monkeypatch.setattr(settings, "sealing_secret", "it-sealing-root-" + "0" * 32)


async def _readers(team: Writes, namespace: str, mint_test_token: Any, org: str = "") -> None:
    """l and r read `namespace` of `org` (the world's by default), each with a token of its
    own (`l-<ns>`, `r-<ns>`) that reads `eng` and `r1` too."""
    w = team.w
    org = org or w.org
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    await grant_rows(
        w.store,
        [
            {
                "org": org,
                "namespace": namespace,
                "subject": who,
                "role": "viewer",
                "version": 1,
                "revoked_at": None,
                **granted,
            }
            for who in ("l", "r")
        ],
    )
    for who in ("l", "r"):
        w.tokens[f"{who}-{namespace}"] = mint_test_token(
            org=org,
            namespaces=[namespace, ENG, R1],
            subject=who,
            roles=["viewer"],
            is_service_account=False,
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            first_party=True,
        )


async def _found(team: Writes, who: str, namespace: str, key: str, **more: Any) -> bool:
    """Whether `who`'s `memory.get` of `key` serves it among every row `who`'s access admits."""
    body = {"namespace": namespace, "agent": AGENT, "memory_key": key, "include_per_item": True}
    body |= more
    return bool((await team.w.ok(who, "memory.get", body))["found"])


async def _listed(team: Writes, who: str, namespace: str) -> set[str]:
    """The keys `who`'s `memory.list` of `namespace` serves, as a bulk read does by
    default: every row it reads, and of the per-item rows those it wrote."""
    listed = await team.w.ok(who, "memory.list", {"namespace": namespace, "agent": "*"})
    return {e["memory_key"] for e in listed["entries"]}


async def test_an_admin_the_items_refuse_takes_neither_per_item_row_and_is_told_of_the_kept_one(
    team: Writes,
) -> None:
    w = team.w
    for sent in ({}, {"include_per_item": True}):
        snap = await w.ok("admin", "namespace.snapshot", {"namespace": ENG, **sent})
        assert {m["memory_key"] for m in snap["memories"]} == {"plain-note"}, sent
        assert snap["labelled_memories"] == [], sent
        assert snap["kept_left_out"] == 1, sent
        # The admin reads no per-item row, so none it could read is left out.
        assert _per_item_entry(snap)["left_out"] == 0, sent
        tail = json.dumps(snap["audit_tail"])
        assert w.p.uri not in tail and "knowledge:" not in tail


async def test_a_person_on_the_list_takes_every_per_item_row_with_its_entries_and_seal(
    team: Writes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sealing_root(monkeypatch)
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG, "include_per_item": True})
    held = {m["memory_key"]: m for m in snap["labelled_memories"]}
    assert set(held) == PER_ITEM_ROWS
    assert {m["memory_key"] for m in snap["memories"]} == {"plain-note"}
    item = {"mirror": w.p.mirror, "source_uri": w.p.uri}
    assert all(m["items"] == [item] for m in held.values())
    assert kept_entries(held["kept-note"]["input_namespaces"]) == ["user:x#kept"]
    assert all(m["version_text"] == str(m["version"]) for m in held.values())
    assert all(len(m["seal"]) == 64 for m in [*held.values(), *snap["memories"]])
    # Without the option: the rows x wrote, its kept one alone. The two left out carry one
    # document, which counts once.
    own = await w.ok("xa", "namespace.snapshot", {"namespace": ENG})
    assert [m["memory_key"] for m in own["labelled_memories"]] == ["kept-note"]
    assert (own["kept_left_out"], _per_item_entry(own)["left_out"]) == (0, 1)


async def test_a_collection_whose_bulk_limit_refuses_the_token_serves_only_its_own_rows(
    team: Writes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = team.w
    monkeypatch.setattr(settings, "knowledge_bulk_per_item_default", "off")
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG, "include_per_item": True})
    assert [m["memory_key"] for m in snap["labelled_memories"]] == ["kept-note"]
    entry = _per_item_entry(snap)
    assert (entry["reason"], entry["setting"]) == ("clamped", "bulk_per_item")


async def test_a_restore_reinstates_each_row_with_its_versions_entries_however_the_file_reads(
    team: Writes,
    mint_test_token: Any,
) -> None:
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG, "include_per_item": True})
    # The file edited to drop a row's entries and items: its id, version and text still
    # match the version stored in `eng`, which x administers.
    for m in snap["labelled_memories"]:
        if m["memory_key"] == "pricing":
            m["input_namespaces"], m["items"] = [], []
    target = f"u-{uuid.uuid4().hex[:8]}"
    out = await w.ok("xa", "namespace.restore", {"target_namespace": target, "payload": snap})
    assert out["restored"] is True
    # Every row verified: none is the restorer's content, kept or labelled by x's read.
    assert not {"written_as_content", "kept", "labelled"} & set(out["counts"]), out
    await _readers(team, target, mint_test_token)
    for key in ("pricing", "roadmap"):
        assert await _found(team, f"l-{target}", target, key), key
        assert not await _found(team, f"r-{target}", target, key), key
    assert await _found(team, "xa", target, "kept-note", user_id="x")
    assert not await _found(team, f"l-{target}", target, "kept-note", user_id="x")
    assert await _found(team, f"r-{target}", target, "plain-note")
    # The restorer wrote every row there, and its check admits the per-item ones.
    assert {"pricing", "roadmap", "plain-note"} <= await _listed(team, "xa", target)


async def test_an_admin_the_items_refuse_restores_a_persons_payload_with_its_entries(
    team: Writes,
    mint_test_token: Any,
) -> None:
    """The admin, on no list, restores x's payload taken with the option: each row is
    reinstated with its version's entries, which the admin's reads do not change, so the
    admin reads neither per-item row it restored and its `memory.list` leaves them out,
    the kept row is x's alone, and every other row reads as in `eng`."""
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG, "include_per_item": True})
    target = f"u-{uuid.uuid4().hex[:8]}"
    out = await w.ok("admin", "namespace.restore", {"target_namespace": target, "payload": snap})
    assert out["restored"] is True
    assert not {"written_as_content", "kept", "labelled"} & set(out["counts"]), out
    await _readers(team, target, mint_test_token)
    for key in ("pricing", "roadmap"):
        assert await _found(team, f"l-{target}", target, key), key
        assert not await _found(team, f"r-{target}", target, key), key
        assert not await _found(team, "admin", target, key), key
    assert await _found(team, "xa", target, "kept-note", user_id="x")
    assert not await _found(team, f"l-{target}", target, "kept-note", user_id="x")
    assert await _found(team, f"r-{target}", target, "plain-note")
    listed = await _listed(team, "admin", target)
    assert "plain-note" in listed and not PER_ITEM_ROWS & listed, listed


async def test_a_payload_restored_into_an_org_without_its_items_serves_their_rows_to_nobody(
    team: Writes,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another org of the deployment holds no copy of `P`: each sealed row is reinstated
    there with its entries and items, so l, on `P`'s list, reads neither row that carries
    it, while a row with no item reads as in `eng`."""
    _sealing_root(monkeypatch)
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG, "include_per_item": True})
    other = unique_org("per-item-other")
    await add_people(w.store, other)
    w.tokens["admin-other"] = mint_test_token(
        org=other, namespaces=["*"], roles=["admin"], subject="sa:ops"
    )
    target = f"u-{uuid.uuid4().hex[:8]}"
    body = {"org": other, "target_namespace": target, "payload": snap}
    out = await w.ok("admin-other", "namespace.restore", body)
    assert out["restored"] is True
    assert not {"written_as_content", "kept", "labelled"} & set(out["counts"]), out
    await _readers(team, target, mint_test_token, org=other)
    for key in ("pricing", "roadmap"):
        for who in ("l", "r"):
            assert not await _found(team, f"{who}-{target}", target, key, org=other), (who, key)
    assert await _found(team, f"r-{target}", target, "plain-note", org=other)


async def test_a_sealed_row_whose_version_is_gone_keeps_its_entries_by_its_seal(
    team: Writes,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store no longer holds a version the file names, as after `eng` is erased or a
    retention merge removed its history: each row is reinstated by its seal, with its
    entries and items, read by exactly the readers it was, and none is the restorer's
    content."""
    _sealing_root(monkeypatch)
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG, "include_per_item": True})
    for table in ("loom.memory_versions", "loom.memory"):
        await w.store.execute(
            f"ALTER TABLE {table} DELETE WHERE org = {{org:String}}"
            " AND namespace IN ({ns:String}, {shadow:String}) SETTINGS mutations_sync = 2",
            {"org": w.org, "ns": ENG, "shadow": SHADOW},
        )
    target = f"u-{uuid.uuid4().hex[:8]}"
    out = await w.ok("xa", "namespace.restore", {"target_namespace": target, "payload": snap})
    assert out["restored"] is True
    assert not {"written_as_content", "kept", "labelled"} & set(out["counts"]), out
    await _readers(team, target, mint_test_token)
    for key in ("pricing", "roadmap"):
        assert await _found(team, f"l-{target}", target, key), key
        assert not await _found(team, f"r-{target}", target, key), key
    assert await _found(team, "xa", target, "kept-note", user_id="x")
    assert not await _found(team, f"l-{target}", target, "kept-note", user_id="x")
    assert await _found(team, f"r-{target}", target, "plain-note")


async def test_a_row_no_version_or_seal_verifies_is_the_restorers_content(
    team: Writes,
) -> None:
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG})
    (plain,) = snap["memories"]
    made = {**plain, "memory_id": str(uuid.uuid4()), "memory_key": "hand-made", "seal": ""}
    theirs = {
        **made,
        "memory_id": str(uuid.uuid4()),
        "memory_key": "for-l",
        "input_namespaces": ["user:l#kept"],
    }
    # A plain person entry names l too: written, it would be l's row, for l alone.
    lone = {**theirs, "memory_id": str(uuid.uuid4()), "memory_key": "l-only"}
    lone["input_namespaces"] = ["user:l"]
    payload = {**snap, "snapshot_id": str(uuid.uuid4()), "memories": [made, theirs, lone]}
    payload |= {"labelled_memories": [], "labelled_memory_count": 0, "memory_count": 3}
    target = f"u-{uuid.uuid4().hex[:8]}"
    out = await w.ok("xa", "namespace.restore", {"target_namespace": target, "payload": payload})
    counts = out["counts"]
    # x read `P` within the window: the hand-made row is kept for x or labelled with `P`.
    assert (counts["written_as_content"], counts["skipped_foreign_person"]) == (1, 2), counts
    assert counts.get("kept", 0) + counts.get("labelled", 0) == 1, counts
    (head,) = await team.heads("hand-made")
    assert head["namespace"] == f"{target}~derived"
    assert await team.items_of(int(head["item_set_id"])) == {w.item_p}
    (tagged,) = await w.store.query_all(
        "SELECT tags FROM loom.memory FINAL WHERE org = {org:String}"
        " AND memory_key = 'hand-made' AND tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org},
    )
    assert f"restored:{payload['snapshot_id']}" in tagged["tags"]
    assert await team.heads("for-l") == await team.heads("l-only") == []


async def test_a_hand_made_decision_its_label_stores_apart_is_left_out_and_counted(
    team: Writes,
) -> None:
    """An unsealed row typed `decision` that names `r1#0` is the restorer's content with that
    entry and with what x read, so its label stores it in the target's derived shadow, where
    no typed record pairs with it: it is left out and counted `skipped_kind_row_apart`, and no row of its
    key is stored under the target or its shadow, while the plain row beside it restores."""
    w = team.w
    snap = await w.ok("xa", "namespace.snapshot", {"namespace": ENG})
    (plain,) = snap["memories"]
    decided = {
        **plain,
        "memory_id": str(uuid.uuid4()),
        "memory_key": "hand-made-decision",
        "memory_type": "decision",
        "input_namespaces": [f"{R1}#0"],
        "seal": "",
    }
    payload = {**snap, "snapshot_id": str(uuid.uuid4()), "memories": [plain, decided]}
    payload |= {"labelled_memories": [], "labelled_memory_count": 0, "memory_count": 2}
    target = f"u-{uuid.uuid4().hex[:8]}"
    out = await w.ok("xa", "namespace.restore", {"target_namespace": target, "payload": payload})
    assert out["restored"] is True
    assert out["counts"]["skipped_kind_row_apart"] == 1, out
    assert not {"written_as_content", "kept", "labelled"} & set(out["counts"]), out
    assert await team.heads("hand-made-decision") == []
    assert target in {h["namespace"] for h in await team.heads("plain-note")}


async def test_a_rollback_reinstates_a_labelled_and_a_kept_version_with_their_entries(
    team: Writes,
) -> None:
    w = team.w
    before = {k: await team.heads(k) for k in ("pricing", "kept-note")}
    as_of = datetime.now(UTC)
    # A later version of each row in the shadow that names no entry and carries no item.
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE ({v:UInt64} AS version, 0 AS label_set_id,"
        " CAST([], 'Array(String)') AS input_namespaces) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND memory_key IN ('pricing', 'kept-note') AND tombstoned_at IS NULL)",
        {"org": w.org, "shadow": SHADOW, "v": time.time_ns()},
    )
    for key in before:
        (changed,) = await team.heads(key)
        assert (changed["entries"], changed["item_set_id"]) == ([], 0), key
    body = {"namespace": ENG, "as_of": as_of.isoformat(), "dry_run": False}
    out = await w.ok("xa", "namespace.rollback", body)
    assert (out["reinstate"], out["remove"]) == (2, 0), out
    await drain_passes(timeout_s=30)
    for key, (was,) in before.items():
        (head,) = await team.heads(key)
        assert (head["namespace"], head["user_id"]) == (SHADOW, was["user_id"]), key
        assert sorted(head["entries"]) == sorted(was["entries"]), key
        assert await team.items_of(int(head["item_set_id"])) == {w.item_p}, key
    assert await _found(team, "l", ENG, "pricing")
    assert not await _found(team, "r", ENG, "pricing")
    assert await _found(team, "xa", ENG, "kept-note", user_id="x")
    assert not await _found(team, "l", ENG, "kept-note", user_id="x")


async def test_a_rollback_reinstates_a_version_whose_item_is_gone_served_to_nobody(
    team: Writes,
) -> None:
    """`P`'s document is gone from the org after `pricing` was stored: a rollback still
    reinstates the version with `P`'s item, which no reader's check admits any more."""
    w = team.w
    as_of = datetime.now(UTC)
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE ({v:UInt64} AS version, 0 AS label_set_id,"
        " CAST([], 'Array(String)') AS input_namespaces) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND memory_key = 'pricing' AND tombstoned_at IS NULL)",
        {"org": w.org, "shadow": SHADOW, "v": time.time_ns()},
    )
    await w.supersede_p()
    body = {"namespace": ENG, "as_of": as_of.isoformat(), "dry_run": False}
    out = await w.ok("xa", "namespace.rollback", body)
    # Neither version is served to the caller. The separate pass restores the
    # stored version without reporting the hidden key in the response.
    assert (out["reinstate"], out["remove"]) == (0, 0), out
    await drain_passes(timeout_s=30)
    (head,) = await team.heads("pricing")
    assert await team.items_of(int(head["item_set_id"])) == {w.item_p}
    for who in ("l", "r", "xa"):
        assert not await _found(team, who, ENG, "pricing"), who
