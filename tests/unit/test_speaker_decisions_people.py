"""The decisions a person erasure finds through their stored people fields, read a page of
keys at a time with no cap, and recorded and judged in pages however many there are.

A defect these fail on: a people-field read that stops at a count or skips or repeats a
key across pages, a step that judges every found decision at once or refuses the person
for their number of decisions, an org-wide confirmation that reads only the namespaces
its requester could, or not the mirror its request includes, a writer's decision read,
judged, scrubbed or redacted by another writer's versions at its key, a census that
passes while a conflict row still holds the person's keys, a read that passes over a
record whose text ClickHouse's JSON functions do not read, a rewrite that leaves a ref
the census counts by the first of two `keys` members, a people read that serves a key of
a ref whose first `keys` member holds none, and a people clear, census or lease read
that binds the namespace's name alone while a labelled write stored a row in the derived
shadow.
"""

from __future__ import annotations

import bisect
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import reach
from server.core import pg
from server.core.naming import not_reserved_sql, shadow_of
from server.erasure.app import speaker_saga
from server.erasure.store import speaker_items
from server.memory.app import decision_versions_read as dvr
from server.memory.app import records as record_app
from server.memory.app import speaker_decisions as sd
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, MemoryKey
from server.memory.domain.redaction_lineage import Version
from server.memory.store import decision_purge as purge_store
from server.memory.store import record_rewrites
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord, KindRecord
from tests.unit import speaker_world as sw
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, view
from tests.unit.speaker_world import NS, World

MANY = 20_001
PLANNING = "zoom://acme/meetings/planning"
MIRROR = "acl-0123456789abcdef0123abcd"
LEFT_MIRROR = "acl-fedcba9876543210fedcabcd"
PKEYS = ["pk-ana"]


def _names(n: int) -> list[str]:
    return [f"decision:{i:05d}" for i in range(n)]


async def test_the_people_fields_are_read_a_page_of_keys_at_a_time_with_no_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two writers' decisions at each key, each its own: (key, writer) order.
    writers = ("ext", "planner")
    held = [(NS, agent, "-", "-", n) for n in _names(MANY // 2 + 1) for agent in writers][:MANY]
    order = [(k[4], *k[1:4]) for k in held]
    asked: list[tuple[MemoryKey | None, int]] = []

    async def keys_holding(
        org: str, ns: str, person_keys: Any, *, after: MemoryKey | None, limit: int
    ) -> list[MemoryKey]:
        asked.append((after, limit))
        start = 0 if after is None else bisect.bisect_right(order, (after[4], *after[1:4]))
        return held[start : start + limit]

    monkeypatch.setattr(sd.purge_store, "keys_holding", keys_holding)
    pages = [p async for p in sd.holding_pages("acme", NS, {"pk-ana"}, limit=sd.HOLDING_PAGE)]
    assert [k for page in pages for k in page] == held
    assert max(len(p) for p in pages) == sd.HOLDING_PAGE
    # Each page starts after the last decision read, and the short last page ends the read.
    assert asked[0] == (None, sd.HOLDING_PAGE)
    assert [a for a, _ in asked[1:]] == [p[-1] for p in pages[:-1]]


async def test_no_person_key_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def keys_holding(*_a: Any, **_kw: Any) -> list[MemoryKey]:
        return []

    monkeypatch.setattr(sd.purge_store, "keys_holding", keys_holding)
    assert [p async for p in sd.holding_pages("acme", NS, set(), limit=5)] == []


async def test_every_decision_a_people_field_names_is_recorded_then_judged_in_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World().install(monkeypatch)
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", sw.SHIP)]))
    world.holding[NS] = [(NS, "planner", "-", "-", n) for n in _names(MANY)]
    judged: list[int] = []
    judge = sd.judge_keys  # the world's

    async def judge_keys(org: str, keys: Any, quoted_of: Any, **kw: Any) -> Any:
        # Every found key is recorded before the first judgement.
        assert len(world.recorded(speaker_items.DECISION_FOUND)) == MANY
        judged.append(len(keys))
        return await judge(org, keys, quoted_of, **kw)

    monkeypatch.setattr(sd, "judge_keys", judge_keys)
    req = sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    run = sw.run_of(sw.stored(req, person_keys=["pk-ana"]))
    await speaker_saga.step_decisions(run)
    assert sum(judged) == MANY
    assert max(judged) == speaker_saga.DECISION_BATCH


async def test_an_org_wide_confirmation_reads_the_namespaces_hidden_from_its_requester(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A run the request started carries the requester and its narrowed audience; to them a
    # restricted namespace is hidden. The step reads it all the same, as a resumed run does:
    # its one read leaves out the mirrors and code stores alone, and the mirror the request
    # includes is read beside it, the one it leaves never.
    ch = RecordingCH().on("SELECT DISTINCT namespace", [{"namespace": n} for n in ("legal", NS)])
    ch.install(monkeypatch)
    req = sw.request(mirrors={MIRROR: "include", LEFT_MIRROR: "leave"})
    run = sw.run_of(sw.stored(req, reach="org", person_keys=["pk-ana"]))
    token = auth_context.current_auth_var.set(object())  # type: ignore[arg-type]
    try:
        with reach.bound(reach.Reach(org=sw.ORG)):
            assert await speaker_saga._people_namespaces(run) == [MIRROR, NS, "legal"]
    finally:
        auth_context.current_auth_var.reset(token)
    (read,) = ch.statements()
    assert read.sql.endswith(f"AND {not_reserved_sql()} ORDER BY namespace")
    assert read.params == {"org": sw.ORG, "schema": SCHEMA_NAME}


def _held_record(rid: str, agent: str, key: str, status: str, keys: list[str], **more: Any) -> str:
    """A decision record of `agent` at `key` whose owner ref holds `keys`, its text
    holding the values `more` too, as Python writes them."""
    ref = json.dumps({"name": "Ana Ruiz", "keys": keys})
    record = json.dumps({"outcome": "ship", "owner_ref": ref, **more}).replace("\\", "\\\\")
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name,"
        " memory_key, identity_agent, user_id, session_id, record_json, status, version)"
        f" VALUES ('{rid}', 'acme', '{NS}', '00000000-0000-0000-0000-0000000000c1',"
        f" 'decision', '{key}', '{agent}', '-', '-', '{record}', '{status}', 1)"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_each_writer_at_a_shared_key_is_its_own_decision() -> None:
    """Two writers' records at one key that hold the person's keys are two decisions, in
    (key, writer) order: the extractor's, which a purge takes whole, is found while another
    writer's record is the active one, and a page starts after the last decision read.
    Fails on a read that answers one writer a key."""
    ch = LocalCH(
        ddl("memory_records"),
        _held_record("00000000-0000-0000-0000-0000000000a1", "ext", "k1", "superseded", PKEYS),
        _held_record("00000000-0000-0000-0000-0000000000a2", "planner", "k1", "active", PKEYS),
        _held_record("00000000-0000-0000-0000-0000000000a3", "planner", "k2", "active", PKEYS),
        _held_record("00000000-0000-0000-0000-0000000000a4", "ext", "k3", "active", ["pk-ben"]),
    )
    first = await purge_store.keys_holding("acme", NS, PKEYS, after=None, limit=2, ch=ch)
    assert first == [(NS, "ext", "-", "-", "k1"), (NS, "planner", "-", "-", "k1")]
    rest = await purge_store.keys_holding("acme", NS, PKEYS, after=first[-1], limit=2, ch=ch)
    assert rest == [(NS, "planner", "-", "-", "k2")]
    # Each writer's decision at the key is judged as holding the keys or not on its own.
    held = await purge_store.holding_of("acme", NS, PKEYS, ["k1", "k3"], ch=ch)
    assert held == {(NS, "ext", "-", "-", "k1"), (NS, "planner", "-", "-", "k1")}


_RECORD_TABLES = ("memory", "memory_records", "memory_record_versions")
_DEPENDENT_TABLES = ("memory_record_fields", "memory_record_conflicts")
# A value in a record's text that makes ClickHouse's JSON functions read no field of the
# text: a number JSON has no token for, and the escape of a text UTF-8 cannot encode.
_UNREAD = [
    pytest.param({"revision": float("nan")}, id="nan"),
    pytest.param({"revision": float("inf")}, id="infinity"),
    pytest.param({"revision": float("-inf")}, id="negative-infinity"),
    pytest.param({"reasoning": "\ud800"}, id="lone-surrogate"),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("more", _UNREAD)
async def test_a_record_text_the_json_functions_do_not_read_is_found_by_the_key_it_holds(
    more: dict[str, Any],
) -> None:
    """Four records, each in the record table and its version table: one whose text the
    JSON functions do not read and whose owner ref holds the person's key, one such text
    holding another person's key, one readable text holding the person's key, and one
    unreadable text holding no key. The key read, the judgement's read, the census and the
    record read find the first by the key in its text and the third by its ref, and never
    the other two; the text the record read answers is the stored one, which Python reads.
    Fails on a read that finds a record only by a ref it can extract, or that takes every
    text it cannot read."""
    rids = [f"00000000-0000-0000-0000-0000000000a{i}" for i in range(1, 5)]
    ch = LocalCH(
        *(ddl(t) for t in (*_RECORD_TABLES, *_DEPENDENT_TABLES)),
        view("memory_record_versions_mv"),
        _held_record(rids[0], "planner", "k1", "active", PKEYS, **more),
        _held_record(rids[1], "planner", "k2", "active", ["pk-ben"], **more),
        _held_record(rids[2], "planner", "k3", "active", PKEYS),
        _held_record(rids[3], "planner", "k4", "active", [], **more),
    )
    found = await purge_store.keys_holding("acme", NS, PKEYS, after=None, limit=10, ch=ch)
    assert found == [(NS, "planner", "-", "-", "k1"), (NS, "planner", "-", "-", "k3")]
    keys = ["k1", "k2", "k3", "k4"]
    assert await purge_store.holding_of("acme", NS, PKEYS, keys, ch=ch) == set(found)
    two = {"loom.memory_records": 2, "loom.memory_record_versions": 2}
    assert await purge_store.people_left("acme", NS, ["k1", "k3"], PKEYS, ch=ch) == two
    assert await purge_store.people_left("acme", NS, ["k2", "k4"], PKEYS, ch=ch) == {}
    read = {
        key: await purge_store.records_holding(
            "acme", NS, key, PKEYS, [], after=sd._FIRST_RECORD, limit=10, ch=ch
        )
        for key in ("k1", "k2")
    }
    assert [r.record_id for r in read["k1"]] == [rids[0]] and read["k2"] == []
    ref = json.loads(parse_record_json(read["k1"][0].record_json)["owner_ref"])
    assert ref["keys"] == PKEYS


_REWRITTEN_FIELDS: list[dict[str, Any]] = [
    {"field_name": "outcome", "field_type": "string", "required": True},
    {"field_name": "owner_ref", "field_type": "string"},
    {"field_name": "revision", "field_type": "integer"},
]


async def _rewrite_kept(ch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The kept decision at key k1 rewritten on `ch` for the person's keys, after which no
    stored text of a record, version or field row holds the key."""

    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return "sid", _REWRITTEN_FIELDS, {str(f["field_name"]): f for f in _REWRITTEN_FIELDS}, ""

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(record_app, "_active_schema", schema)
    monkeypatch.setattr(record_app, "get_client", lambda: ch)
    monkeypatch.setattr(record_rewrites, "_default_client", lambda: ch)
    monkeypatch.setattr(purge_store, "_default_client", lambda: ch)
    assert (
        await sd.restamp_kept("acme", (NS, "planner", "-", "-", "k1"), [], person_keys=PKEYS) == 0
    )
    holding = "SELECT count() AS n FROM {} WHERE position({}, 'pk-ana') > 0"
    for table, text in (
        ("loom.memory_records", "record_json"),
        ("loom.memory_record_versions", "record_json"),
        ("loom.memory_record_fields", "value_string"),
    ):
        assert int((await ch.query_one(holding.format(table, text)))["n"]) == 0, table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_rewrite_leaves_no_key_in_a_record_whose_text_the_json_functions_did_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept decision whose key holds a readable record and a record row with no field
    rows whose text holds a NaN, both naming the person. The rewrite of the kept decision
    reads both, writes both again without the person's keys and deletes their lower rows:
    no stored text of the key holds the key, every text is valid JSON, and the census
    counts nothing. Fails when a stored text of the key holds the key after the rewrite,
    or when the rewrite stores a text that is not valid JSON."""
    good, left = (f"00000000-0000-0000-0000-0000000000a{i}" for i in (1, 2))
    tables = (*_RECORD_TABLES, *_DEPENDENT_TABLES)
    ch = KeptCH(tmp_path, *(ddl(t) for t in tables), view("memory_record_versions_mv"))
    ref = json.dumps({"keys": PKEYS, "name": "Ana Ruiz"})
    held = {"schema_id": "00000000-0000-0000-0000-0000000000c1", "schema_name": SCHEMA_NAME}
    held |= {"org": "acme", "namespace": NS, "memory_key": "k1", "identity_agent": "planner"}
    texts = {
        good: json.dumps({"outcome": "ship", "owner_ref": ref}),
        left: json.dumps({"outcome": "hold", "owner_ref": ref, "revision": float("nan")}),
    }
    await ch.insert(
        "loom.memory_records",
        [
            held | {"record_id": good, "record_json": texts[good], "status": "superseded"},
            held | {"record_id": left, "record_json": texts[left], "status": "active"},
        ],
    )
    stored = {"org": "acme", "namespace": NS, "schema_name": SCHEMA_NAME, "record_id": good}
    await ch.insert(
        "loom.memory_record_fields",
        [
            stored | {"field_name": "outcome", "field_type": "string", "value_string": "ship"},
            stored | {"field_name": "owner_ref", "field_type": "string", "value_string": ref},
        ],
    )
    await _rewrite_kept(ch, monkeypatch)
    rows = await ch.query_all(
        "SELECT toString(record_id) AS rid, record_json, isValidJSON(record_json) AS valid"
        " FROM loom.memory_records FINAL ORDER BY record_id"
    )
    assert [(r["rid"], r["valid"]) for r in rows] == [(good, 1), (left, 1)]
    cleared = json.dumps({"keys": [], "name": "Ana Ruiz"}, separators=(",", ":"))
    assert [json.loads(r["record_json"]) for r in rows] == [
        {"outcome": "ship", "owner_ref": cleared},
        {"outcome": "hold", "owner_ref": cleared, "revision": None},
    ]
    assert await purge_store.people_left("acme", NS, ["k1"], PKEYS, ch=ch) == {}


async def _kept_with_owner_ref(path: Path, ref: str) -> KeptCH:
    """A database kept under `path` holding the kept decision at key k1: one active record
    whose `owner_ref` is the text `ref`, with its version row and the field rows of its
    outcome and its owner ref."""
    rid = "00000000-0000-0000-0000-0000000000a1"
    tables = (*_RECORD_TABLES, *_DEPENDENT_TABLES)
    ch = KeptCH(path, *(ddl(t) for t in tables), view("memory_record_versions_mv"))
    held = {"schema_id": "00000000-0000-0000-0000-0000000000c1", "schema_name": SCHEMA_NAME}
    held |= {"org": "acme", "namespace": NS, "memory_key": "k1", "identity_agent": "planner"}
    text = json.dumps({"outcome": "ship", "owner_ref": ref})
    await ch.insert(
        "loom.memory_records",
        [held | {"record_id": rid, "record_json": text, "status": "active"}],
    )
    stored = {"org": "acme", "namespace": NS, "schema_name": SCHEMA_NAME, "record_id": rid}
    await ch.insert(
        "loom.memory_record_fields",
        [
            stored | {"field_name": "outcome", "field_type": "string", "value_string": "ship"},
            stored | {"field_name": "owner_ref", "field_type": "string", "value_string": ref},
        ],
    )
    return ch


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_rewrite_leaves_no_key_in_a_ref_that_names_keys_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept decision's record whose owner ref names `keys` twice: the first member holds
    the person's key, which the stored match and the census read, and the last holds none,
    which the rewrite reads. The census counts the record, its version and its ref's field
    row before the rewrite. The rewrite writes the ref with one `keys` member, in the
    record and in the field row, and deletes the lower rows: no stored text of the key
    holds the key and the census counts nothing. Fails when the rewrite leaves the ref as
    stored, which the census counts at every run, and when one of the three stored
    matches reads another member than the first."""
    ch = await _kept_with_owner_ref(tmp_path, '{"keys":["pk-ana"],"name":"Ana Ruiz","keys":[]}')
    assert await purge_store.people_left("acme", NS, ["k1"], PKEYS, ch=ch) == {
        "loom.memory_records": 1,
        "loom.memory_record_versions": 1,
        "loom.memory_record_fields": 1,
    }
    await _rewrite_kept(ch, monkeypatch)
    rows = await ch.query_all("SELECT record_json FROM loom.memory_records FINAL")
    cleared = json.dumps({"keys": [], "name": "Ana Ruiz"}, separators=(",", ":"))
    assert [json.loads(r["record_json"]) for r in rows] == [
        {"outcome": "ship", "owner_ref": cleared}
    ]
    refs = await ch.query_all(
        "SELECT value_string FROM loom.memory_record_fields FINAL WHERE field_name = 'owner_ref'"
    )
    assert [r["value_string"] for r in refs] == [cleared]
    assert await purge_store.people_left("acme", NS, ["k1"], PKEYS, ch=ch) == {}


def _side(keys: list[str]) -> str:
    """A conflict side as a record write stores it: the JSON of the record's value, here a
    ref's JSON text (`decision_people.to_record`), so a JSON string."""
    return json.dumps(json.dumps({"name": "Ana Ruiz", "keys": keys}))


def _conflict(field: str, prior: str, incoming: str, keys: list[str]) -> str:
    """A conflict row of `field` at key k1 whose prior side, `prior`'s, holds `keys`, and
    whose incoming side holds none."""
    sides = f"'{_side(keys)}', '{_side([])}'".replace("\\", "\\\\")
    return (
        "INSERT INTO loom.memory_record_conflicts (org, namespace, schema_name, memory_key,"
        " field_name, prior_value, incoming_value, prior_record_id, incoming_record_id)"
        f" VALUES ('acme', '{NS}', 'decision', 'k1', '{field}', {sides}, '{prior}', '{incoming}')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_conflict_row_holding_the_persons_keys_is_counted_and_selects_its_record() -> None:
    """A rewrite deletes a record's conflict rows last: a run that stopped before that
    delete leaves an owner conflict holding the person's keys though no record, version
    or field row does. The census counts it and the record read selects the record whose
    value holds the keys, so the next run's rewrite deletes it; a conflict on another
    field, or holding other keys, counts for nothing. Each side is seeded as a record
    write stores it. Fails on a census that passes with the keys still stored, and on a
    match that reads a side as the ref itself rather than its JSON string."""
    held_rid, other = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000a2"
    ch = LocalCH(
        *(ddl(t) for t in ("memory", "memory_records", "memory_record_versions")),
        *(ddl(t) for t in ("memory_record_fields", "memory_record_conflicts")),
        _held_record(held_rid, "ext", "k1", "superseded", []),
        _held_record(other, "ext", "k1", "active", []),
        _conflict("owner_ref", held_rid, other, PKEYS),
        _conflict("outcome", other, held_rid, PKEYS),
        _conflict("decision_maker_ref", other, held_rid, ["pk-ben"]),
    )
    left = await purge_store.people_left("acme", NS, ["k1"], PKEYS, ch=ch)
    assert left == {"loom.memory_record_conflicts": 1}
    found = await purge_store.records_holding(
        "acme", NS, "k1", PKEYS, [], after=sd._FIRST_RECORD, limit=10, ch=ch
    )
    assert [r.record_id for r in found] == [held_rid]


def _memory_row(ns: str, agent: str, key: str, tags: list[str], **more: str) -> str:
    """A memory row of `agent` at `key` under `ns`, carrying `tags`; `more` sets other
    columns as SQL expressions."""
    cols = ", ".join(
        ("org, namespace, agent, user_id, session_id, memory_key, memory_id, version, tags", *more)
    )
    values = ", ".join(
        (
            f"'acme', '{ns}', '{agent}', '-', '-', '{key}'",
            f"'00000000-0000-0000-0000-0000000000{len(agent):02d}', 2, {tags!r}",
            *more.values(),
        )
    )
    return f"INSERT INTO loom.memory ({cols}) VALUES ({values})"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_persons_tags_on_a_row_stored_in_the_shadow_are_found_and_counted() -> None:
    """A labelled write stored a writer's row at the decision's key in the namespace's
    derived shadow, with its identity and id and its people tags, leaving a move's
    tombstone under the namespace's name, where the key's records stay; another writer's
    row under the namespace's name holds the tag too. The people clear's read
    (`tagged_heads`) finds both live rows, each under the name that holds it, the census
    (`people_left`) counts both, and the writers the clear's leases are taken for
    (`identities_at`) include the row under the shadow's name, the namespace's half of
    the moved row read as a move's tombstone and the served rows as not. Fails when any of
    them binds the namespace's name alone: the clear leaves the person's keys on the
    shadow's row and the census passes with them still stored; or when the identity read
    reads no move's tombstone, or reads one where a row is served."""
    shadow = shadow_of(NS)
    tag = f"decision:owner:{PKEYS[0]}"
    ch = LocalCH(
        *(ddl(t) for t in ("memory", "memory_versions", "shared", "shared_versions")),
        *(ddl(t) for t in ("memory_records", "memory_record_versions")),
        *(ddl(t) for t in ("memory_record_fields", "memory_record_conflicts")),
        _memory_row(NS, "planner", "k1", [tag]),
        _memory_row(shadow, "extractor", "k1", [tag, "decision"]),
        _memory_row(
            NS,
            "extractor",
            "k1",
            [tag, "decision"],
            tombstoned_at="'2026-01-02 00:00:00'",
            source_trace=f"'{SUPERSEDED_TRACE}'",
        ),
        _memory_row(shadow, "other", "k2", [tag]),
    )
    heads = await purge_store.tagged_heads("acme", NS, ["k1"], PKEYS, ch=ch)
    assert heads == [
        ("acme", NS, "planner", "-", "-", "k1"),
        ("acme", shadow, "extractor", "-", "-", "k1"),
    ]
    left = await purge_store.people_left("acme", NS, ["k1"], PKEYS, ch=ch)
    assert left == {"loom.memory": 2}
    found = await purge_store.identities_at("acme", NS, ["k1"], ch=ch)
    assert {i: h.moved for i, h in found.items()} == {
        ("acme", NS, "extractor", "-", "-", "k1"): True,
        ("acme", NS, "planner", "-", "-", "k1"): False,
        ("acme", shadow, "extractor", "-", "-", "k1"): False,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_rewrite_clearing_the_persons_keys_deletes_only_the_conflicts_holding_them(
    tmp_path: Path,
) -> None:
    """A record that only loses the person's keys loses the owner and decision maker
    conflict rows whose side of its own holds one of them, as prior or incoming. An open
    owner conflict between two other people that names it stays accurate after the
    rewrite and stays, and so does a conflict on another field and one whose side holding
    the keys is another record's, which that record's own rewrite deletes. Fails on a
    rewrite that deletes every owner or decision maker conflict naming the record."""
    rid = "00000000-0000-0000-0000-0000000000a1"
    others = [f"00000000-0000-0000-0000-0000000000b{i}" for i in range(5)]
    # (field, prior record, incoming record, the prior side's keys, the incoming side's)
    sides = {
        "held as prior": ("owner_ref", rid, others[0], PKEYS, []),
        "held as incoming": ("decision_maker_ref", others[1], rid, [], PKEYS),
        "never held": ("owner_ref", rid, others[2], ["pk-alice"], ["pk-bob"]),
        "other field": ("outcome", rid, others[3], PKEYS, []),
        "other record's side": ("owner_ref", others[4], rid, PKEYS, []),
    }
    rows = [
        {
            "org": "acme",
            "namespace": NS,
            "schema_name": SCHEMA_NAME,
            "memory_key": "k1",
            "field_name": field,
            "prior_value": _side(prior_keys),
            "incoming_value": _side(incoming_keys),
            "prior_record_id": prior,
            "incoming_record_id": incoming,
            "version": i,
        }
        for i, (field, prior, incoming, prior_keys, incoming_keys) in enumerate(sides.values())
    ]
    tables = ("memory_records", "memory_record_fields", "memory_record_versions")
    ch = KeptCH(tmp_path, *(ddl(t) for t in (*tables, "memory_record_conflicts")))
    await ch.insert("loom.memory_record_conflicts", rows)
    # The record as the rewrite wrote it at 9; it holds no row, so no copy is written.
    row = {"record_id": rid, "record_json": json.dumps({"owner_ref": _side([])}), "version": 9}
    await record_rewrites.delete_below(
        "acme",
        NS,
        SCHEMA_NAME,
        "k1",
        {rid: row},
        ["owner_ref"],
        version=9,
        conflict_keys=PKEYS,
        ch=ch,
    )
    left = await ch.query_all("SELECT version FROM loom.memory_record_conflicts ORDER BY version")
    assert [list(sides)[r["version"]] for r in left] == [
        "never held",
        "other field",
        "other record's side",
    ]


E_KEY = (NS, EXTRACTOR_AGENT, "-", "-", "k1")
P_KEY = (NS, "planner", "-", "-", "k1")
_EXTRACTOR = E_KEY[1:4]
_PLANNER = P_KEY[1:4]


def _kind_record(rid: str, writer: tuple[str, str, str], status: str, minute: int) -> KindRecord:
    when = sw.WHEN + timedelta(minutes=minute)
    return KindRecord("k1", writer, rid, json.dumps({"outcome": rid}), when, status, when)


async def test_the_version_reader_answers_each_writer_at_a_key_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two writers each hold an active record of one key: each is its own decision, read
    under its decision key with its own records, memory versions and proposals, a
    superseded one too. Fails on a read that answers one writer a key, whichever it keeps,
    another writer's versions under a writer's decision key, or only pending proposals."""
    asked: dict[str, Any] = {}

    async def active(org: str, ns: str, keys: Any) -> list[DecisionRecord]:
        return [
            DecisionRecord("k1", "{}", sw.WHEN, False, rid, writer)
            for rid, writer in (("p1", _PLANNER), ("e1", _EXTRACTOR))
        ]

    async def history(org: str, ns: str, schema: str, writers: Any) -> list[KindRecord]:
        asked["history"] = sorted(writers)
        return [
            _kind_record("e0", _EXTRACTOR, "superseded", 0),
            _kind_record("p0", _PLANNER, "superseded", 1),
            _kind_record("e1", _EXTRACTOR, "active", 2),
            _kind_record("p1", _PLANNER, "active", 3),
        ]

    async def edges(org: str, keys: Any) -> dict[MemoryKey, Any]:
        asked["edges"] = list(keys)
        return {}

    async def writer_versions(
        org: str, ns: str, writers: Any, **_kw: Any
    ) -> dict[Any, list[Version]]:
        return {
            (*_EXTRACTOR, "k1"): [Version(10, "a"), Version(20, "b")],
            (*_PLANNER, "k1"): [Version(15, "c")],
        }

    async def first(org: str, ns: str, schema: str, keys: Any) -> dict[str, int]:
        return {"e0": 10, "e1": 20, "p0": 12, "p1": 15}

    async def stored(org: str, ns: str, keys: Any) -> dict[str, list[Proposal]]:
        proposal = Proposal(
            key=P_KEY,
            proposal_id="prop-1",
            base_record_id="p1",
            record_json="{}",
            source_class="derived",
            said_at=sw.WHEN,
            doc_namespace=NS,
            source_uri=PLANNING,
            doc_user_id="-",
            quotes=(),
            state="superseded",
            decided_by="",
            decided_at=None,
            created_at=sw.WHEN,
            version=1,
        )
        return {"k1": [proposal]}

    monkeypatch.setattr(dvr.records, "active_decision_records", active)
    monkeypatch.setattr(dvr.records, "kind_record_history", history)
    monkeypatch.setattr(dvr.decision_sources, "edges_of_decisions", edges)
    monkeypatch.setattr(dvr.records, "writer_versions", writer_versions)
    monkeypatch.setattr(dvr.records, "first_versions", first)
    monkeypatch.setattr(dvr.decision_proposals, "stored_of", stored)
    read = await dvr.versions("acme", NS, ["k1"], with_proposals=True)
    assert asked == {
        "history": [("k1", *_EXTRACTOR), ("k1", *_PLANNER)],
        "edges": [E_KEY, P_KEY],
    }
    assert {
        k: [(v.version_id, v.current, v.memory_versions) for v in vs] for k, vs in read.items()
    } == {
        E_KEY: [("e0", False, (10,)), ("e1", True, (20,))],
        P_KEY: [("p0", False, ()), ("p1", True, (15,)), ("prop-1", False, ())],
    }
    assert (read[P_KEY][-1].proposal, read[P_KEY][-1].status) == (True, "superseded")


async def test_each_writer_at_a_key_is_judged_scrubbed_and_redacted_on_its_own_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor's and a planner's decision at one key, an earlier version of each
    quoting the person, the planner's records alone holding the person's keys: each is
    judged on its own versions and on its own records, and its scrub stamps its own edges
    and redacts its own memory versions. Fails when a writer's decision is judged on
    another writer's versions, so its quoting version is never scrubbed, or scrubs and
    redacts ids that are not its own."""
    read = {
        E_KEY: [
            sw.version("e0", "ship", memory_versions=(10,)),
            sw.version("e1", "ship later", current=True, memory_versions=(20,)),
        ],
        P_KEY: [
            sw.version("p0", "hold", memory_versions=(12,)),
            sw.version("p1", "hold off", current=True, memory_versions=(15,)),
        ],
    }
    stamped: list[tuple[MemoryKey, list[str], str | None]] = []
    redacted: list[tuple[str, int]] = []

    async def versions(org: str, ns: str, keys: Any, *, with_proposals: bool, **_kw: Any) -> Any:
        return read

    async def holding_of(org: str, ns: str, person_keys: Any, keys: Any) -> set[MemoryKey]:
        return {P_KEY}

    async def active(org: str, ns: str, keys: Any) -> list[Any]:
        return [
            SimpleNamespace(record_id=rid, identity=writer)
            for rid, writer in (("p1", _PLANNER), ("e1", _EXTRACTOR))
        ]

    async def stamp(org: str, key: Any, ids: Any, *, active_id: str | None, cause: str) -> int:
        stamped.append((key, list(ids), active_id))
        return 0

    async def unstamped(*_a: Any, **_kw: Any) -> int:
        return 0

    async def version_ids(org: str, targets: Any) -> dict[Any, str]:
        return {(k, v): f"m-{k[1]}" for k, v in targets}

    async def target(org: str, memory_id: str, version: int) -> Any:
        return SimpleNamespace(redacted_at=None)

    async def redact(org: str, t: Any, version: int, **kw: Any) -> Any:
        redacted.append((kw["memory_id"], version))
        return SimpleNamespace(refused_head=False)

    monkeypatch.setattr(sd.decision_versions_read, "versions", versions)
    monkeypatch.setattr(sd.purge_store, "holding_of", holding_of)
    monkeypatch.setattr(sd.records, "active_decision_records", active)
    monkeypatch.setattr(sd.store, "stamp_versions", stamp)
    monkeypatch.setattr(sd.store, "unstamped", unstamped)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd.decision_purge, "find_history_target", target)
    monkeypatch.setattr(sd.decision_purge.curation, "redact_version", redact)
    quoted = sd.quoted_in({E_KEY: {"e0"}, P_KEY: {"p0"}})
    judged = await sd.judge_keys(
        "acme", [E_KEY, P_KEY], quoted, person_keys=PKEYS, needles=frozenset()
    )
    assert {k: (j.judgement, dict(j.scrub), j.clear) for k, j in judged.items()} == {
        E_KEY: ("scrub_only", {"e0": (10,)}, False),
        P_KEY: ("naming", {"p0": (12,)}, True),
    }
    for k in (E_KEY, P_KEY):
        assert await sd.scrub_versions("acme", k, judged[k].scrub, redacted_by="erasure") == 0
    assert stamped == [(E_KEY, ["e0"], "e1"), (P_KEY, ["p0"], "p1")]
    assert redacted == [(f"m-{EXTRACTOR_AGENT}", 10), ("m-planner", 12)]


@pytest.mark.parametrize("apart", [True, False], ids=["erasure", "preview"])
async def test_an_erasures_judgement_reads_the_versions_under_both_names(
    monkeypatch: pytest.MonkeyPatch, apart: bool
) -> None:
    """An erasure's judgement (`apart`) reads each page's versions under both names of the
    namespace, where a labelled write stores a version in the derived shadow, so its scrub
    redacts that version too and its census counts it; a preview's reads what its caller
    is served. Fails when the page read drops `every_name`: the shadow's versions keep the
    person's text while the census passes."""
    asked: list[Any] = []

    async def versions(org: str, ns: str, keys: Any, *, with_proposals: bool, **kw: Any) -> Any:
        asked.append(kw.get("every_name"))
        return {E_KEY: [sw.version("e0", "ship", current=True, memory_versions=(10,))]}

    async def holding_of(org: str, ns: str, person_keys: Any, keys: Any) -> set[MemoryKey]:
        return set()

    monkeypatch.setattr(sd.decision_versions_read, "versions", versions)
    monkeypatch.setattr(sd.purge_store, "holding_of", holding_of)
    quoted = sd.quoted_in({E_KEY: {"e0"}})
    judged = await sd.judge_keys(
        "acme", [E_KEY], quoted, person_keys=PKEYS, needles=frozenset(), apart=apart
    )
    assert judged[E_KEY].judgement == "quoting"
    assert asked == [apart]
