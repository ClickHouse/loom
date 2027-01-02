"""A kept decision's writes: its records rewritten once from storage, each change built
from the version read, its scrubbed versions' edges stamped and memory versions redacted,
and its people tags cleared over the live heads it read; and the census of what kept
decisions still hold. The stores are fakes; the statements are checked by their own
tests.

A defect these fail on: a record rewritten from a stale copy, a kept record left holding
the person's keys or written outside the erasure form that drops its lower versions, a
record whose keys alone go losing a conflict that never held the person, a record moved
since the read reported as done, a rewrite that holds no review lease of a writer whose
records it changes, an edge a stamp left reported as done, a tag clear lost to a head
written since its read, a census that reads one decision a statement, and one that passes
under the Postgres authority while a scrubbed version's revision or a cleared tag is
still held there, the derived shadow's heads included, and a scrub or census that misses
a memory version a labelled write stored in the derived shadow.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.core.ch import decision_reads_var
from server.core.naming import shadow_of
from server.memory.app import decision_purge
from server.memory.app import speaker_decisions as sd
from server.memory.domain.decision_verdicts import Kept
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_purge as purge_store
from server.memory.store import pg_memory, record_rewrites, records
from server.memory.store.decision_purge import HeldRecord
from server.memory.store.pg_memory import AdmissionContendedError
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

KEY = ("eng", EXTRACTOR_AGENT, "-", "-", "decision.launch")
KEYS = ("pk-ana",)
R1 = "00000000-0000-0000-0000-0000000000a1"
R2 = "00000000-0000-0000-0000-0000000000a2"


def _record(**over: Any) -> str:
    return json.dumps(
        {
            "outcome": "ship on friday",
            "owner": "Ana Ruiz",
            "owner_ref": json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana"]}),
            **over,
        }
    )


async def test_each_kept_record_is_rewritten_once_from_the_version_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [[HeldRecord(R1, 4, _record()), HeldRecord(R2, 7, _record())]]
    asked: list[dict[str, Any]] = []
    writes: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def records_holding(org: str, ns: str, key: str, person_keys: Any, ids: Any, **kw: Any):
        asked.append({"keys": list(person_keys), "ids": sorted(ids), "after": kw["after"]})
        return pages.pop(0) if pages else []

    async def restamp_records(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any):
        writes.append((dict(changes), kw))
        return len(changes) - (R2 in changes)

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    monkeypatch.setattr(sd.record_writes, "restamp_records", restamp_records)
    left = await sd.restamp_kept("acme", KEY, {R1}, person_keys=KEYS)
    # One record moved since its read: the caller runs it again.
    assert left == 1
    assert asked[0] == {"keys": ["pk-ana"], "ids": [R1], "after": sd._FIRST_RECORD}
    # Both in the erasure form, which drops the lower versions holding the texts or keys:
    # the scrubbed record with every conflict naming it, the record whose keys alone go
    # with its owner and decision maker conflicts holding the keys alone.
    [(scrubbed, scrub_kw), (cleared, clear_kw)] = writes
    assert scrub_kw == {"scrub": True}
    assert clear_kw == {"scrub": True, "conflict_keys": KEYS}
    changes = scrubbed | cleared
    assert {rid: c.read_version for rid, c in changes.items()} == {R1: 4, R2: 7}
    assert list(scrubbed) == [R1] and list(cleared) == [R2]
    assert changes[R1].record_json["outcome"] == "" and changes[R1].record_json["scrubbed"]
    assert changes[R2].record_json["outcome"] == "ship on friday"
    for c in changes.values():
        assert json.loads(str(c.record_json["owner_ref"]))["keys"] == []
        assert c.record_json["owner"] == "Ana Ruiz"


async def test_a_kept_decision_with_nothing_to_rewrite_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def records_holding(*_a: Any, **_kw: Any) -> list[HeldRecord]:
        return []

    async def restamp_records(*_a: Any, **_kw: Any) -> int:
        raise AssertionError("nothing to rewrite")

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    monkeypatch.setattr(sd.record_writes, "restamp_records", restamp_records)
    assert await sd.restamp_kept("acme", KEY, set(), person_keys=KEYS) == 0


async def test_a_kept_decision_changing_no_record_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept decision whose only change is a proposal deleted scrubs no version and
    clears no key: no record is read for it."""

    async def records_holding(*_a: Any, **_kw: Any) -> list[HeldRecord]:
        raise AssertionError("no record to rewrite")

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    assert await sd.restamp_kept("acme", KEY, {}, person_keys=frozenset()) == 0


_OWN = ("acme", *KEY)
_PLANNER = ("acme", KEY[0], "planner", "-", "-", KEY[4])
_SHARED = ("acme", KEY[0], "shared", "-", "-", KEY[4])


@pytest.mark.parametrize(
    ("held", "rows", "leased"),
    [
        (
            {_OWN: "m-2", _PLANNER: "m-1", _SHARED: ""},
            {_OWN: "m-2", _PLANNER: "m-1"},
            ["m-1", "m-2"],
        ),
        ({_PLANNER: "m-3"}, {_PLANNER: "m-3"}, ["m-3"]),
        ({}, {}, []),
    ],
    ids=["kept", "purged", "none"],
)
async def test_a_kept_decision_is_rewritten_under_every_writers_review_lease_at_its_key(
    monkeypatch: pytest.MonkeyPatch,
    held: dict[Any, str],
    rows: dict[Any, str],
    leased: list[str],
) -> None:
    """The erasure's writes of a kept decision rewrite any writer's records at the memory
    key and untag any writer's row there, so they hold the review lease of every writer's
    row at the key, in memory-id order: the extractor's, which the decision cascade holds
    while it rewrites the key's records, and another writer's, which another erasure
    keeping that writer's decision holds. A purged key's people clear takes the leases of
    the rows other writers keep; a key with no row takes none. The rows are read by
    identity as a decision statement, deleted ones too, whoever asked. Fails when a writer
    whose records the block rewrites is left out, when the leases come in another order,
    or when the lookup is the read that serves a row."""
    taken: list[tuple[str, str]] = []
    asked: list[tuple[list[Any], dict[str, Any], bool]] = []

    @asynccontextmanager
    async def review_lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
        taken.append((org, memory_id))
        yield

    async def identities_at(org: str, ns: str, keys: Any, **_kw: Any) -> dict[Any, Any]:
        assert (org, ns, list(keys)) == ("acme", KEY[0], [KEY[4]])
        return {
            i: sd.purge_store.Held(datetime(2026, 1, 1, tzinfo=UTC), m, False)
            for i, m in held.items()
        }

    async def by_identity(idents: Any, **kw: Any) -> dict[Any, Any]:
        asked.append((list(idents), kw, decision_reads_var.get()))
        return {i: SimpleNamespace(memory_id=m) for i, m in rows.items()}

    monkeypatch.setattr(sd, "review_lease", review_lease)
    monkeypatch.setattr(sd.purge_store, "identities_at", identities_at)
    monkeypatch.setattr(sd, "memory_rows_by_identity_keys", by_identity)
    async with sd.rewrite_lease("acme", KEY):
        assert taken == [("acme", m) for m in leased]
    [(idents, kw, decision)] = asked
    assert idents == sorted({_OWN, *(i for i, m in held.items() if m)})
    assert kw == {"sequential": True, "include_tombstoned": True} and decision


@pytest.mark.parametrize(("conflict_keys", "keys"), [(None, None), (KEYS, list(KEYS))])
async def test_the_erasure_form_deletes_the_conflicts_holding_the_keys_it_is_given(
    conflict_keys: Any, keys: Any
) -> None:
    """A scrubbed record loses every conflict row naming it; a record whose keys alone go
    keeps every conflict but its owner and decision maker ones holding the keys, such as
    an open one on the outcome or between two other people. Both lose every lower
    version but the copy of the row written at 9 kept at 4, the version the record was
    first written at, in the mirror."""
    ch = RecordingCH()
    ch.on("min(version) AS first", [{"rid": R1, "first": 4}])
    written = {"record_id": R1, "record_json": _record(outcome=""), "version": 9}
    await record_rewrites.delete_below(
        "acme",
        "eng",
        "decision",
        KEY[4],
        {R1: written},
        ["outcome", "owner_ref"],
        version=9,
        conflict_keys=conflict_keys,
        ch=ch,
    )
    assert ch.inserted("loom.memory_records") == [{**written, "version": 4}]
    sent = ch.statements(kind="execute")
    assert [s.sql.split()[2] for s in sent] == [
        "loom.memory_records",
        "loom.memory_record_fields",
        "loom.memory_record_versions",
        "loom.memory_record_conflicts",
    ]
    assert sent[2].params["kept"] == [(R1, 4, written["record_json"])]
    assert "NOT IN {kept:" in sent[2].sql and "{kept:" not in sent[0].sql + sent[1].sql
    conflicts = sent[-1]
    assert ("field_name IN" in conflicts.sql) is (keys is not None)
    assert conflicts.params.get("person_keys") == keys


async def test_the_people_tags_are_cleared_over_heads_read_again_after_a_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = ("acme", *KEY)
    tags = ["decision", f"decision:owner:{KEYS[0]}", "decision:owner:pk-ben"]
    heads = [SimpleNamespace(tags=tags, version=3), SimpleNamespace(tags=tags, version=5)]
    written: list[list[Any]] = []
    attempts = {"n": 0}

    async def tagged_heads(*_a: Any, **_kw: Any) -> list[Any]:
        return [ident]

    async def rows_by_identity(idents: Any, **_kw: Any) -> dict[Any, Any]:
        return {ident: heads.pop(0)}

    def build(head: Any, *, version: int, tags: list[str]) -> dict[str, Any]:
        return {"over": head.version, "tags": tags}

    async def insert(rows: Any, read: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise AdmissionContendedError("a head was written since its read")
        written.append(list(rows))

    monkeypatch.setattr(decision_purge.store, "tagged_heads", tagged_heads)
    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(decision_purge, "build_memory_version_row", build)
    monkeypatch.setattr(decision_purge, "version_over", lambda head, version: version)
    monkeypatch.setattr(decision_purge, "insert_versions_over_heads", insert)
    assert await decision_purge.clear_people("acme", KEY, KEYS) == 1
    assert written == [[{"over": 5, "tags": ["decision", "decision:owner:pk-ben"]}]]


async def test_a_tag_clear_takes_its_tags_off_the_own_row_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the people tags a removal of a decision's source takes off the
    extractor's row are taken off another writer's row at the same key too, or take the
    same person's tag of a field that stays with them."""
    owner, maker = f"decision:owner:{KEYS[0]}", f"decision:maker:{KEYS[0]}"
    read: list[Any] = []
    written: list[Any] = []

    async def rows_by_identity(idents: Any, **_kw: Any) -> dict[Any, Any]:
        read.extend(idents)
        return {i: SimpleNamespace(tags=["decision", owner, maker], version=3) for i in idents}

    async def insert(rows: Any, heads: Any) -> None:
        written.extend(rows)

    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(decision_purge, "build_memory_version_row", lambda head, **kw: kw["tags"])
    monkeypatch.setattr(decision_purge, "version_over", lambda head, version: version)
    monkeypatch.setattr(decision_purge, "insert_versions_over_heads", insert)
    assert await decision_purge.clear_tags("acme", KEY, [owner]) == 1
    assert read == [("acme", *KEY)]
    assert written == [["decision", maker]]


async def test_a_scrub_stamps_the_edges_reports_those_left_and_redacts_each_memory_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stamped: list[tuple[list[str], str | None]] = []
    redacted: list[tuple[int, str, dict[str, Any]]] = []

    async def active(org: str, ns: str, keys: Any) -> list[Any]:
        return [SimpleNamespace(record_id=R2, identity=KEY[1:4])]

    async def stamp(org: str, key: Any, ids: Any, *, active_id: str | None, cause: str) -> int:
        stamped.append((list(ids), active_id))
        return 0

    async def unstamped(org: str, key: Any, ids: Any, *, active_id: str | None) -> int:
        return 1  # an edge rewritten since the stamp's read

    async def version_ids(org: str, versions: Any) -> dict[Any, str]:
        assert sorted(versions) == [(KEY, 2), (KEY, 3)]
        return {(KEY, 2): "m-1", (KEY, 3): "m-1"}

    async def target(org: str, memory_id: str, version: int) -> Any:
        return SimpleNamespace(redacted_at=None)

    async def redact(org: str, t: Any, version: int, **kw: Any) -> Any:
        redacted.append((version, kw["memory_id"], kw))
        return SimpleNamespace(refused_head=False)

    monkeypatch.setattr(sd.records, "active_decision_records", active)
    monkeypatch.setattr(sd.store, "stamp_versions", stamp)
    monkeypatch.setattr(sd.store, "unstamped", unstamped)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd.decision_purge, "find_history_target", target)
    monkeypatch.setattr(sd.decision_purge.curation, "redact_version", redact)
    assert await sd.scrub_versions("acme", KEY, {R1: (3, 2)}, redacted_by="erasure") == 1
    assert stamped == [([R1], R2)]
    assert [(v, m) for v, m, _ in redacted] == [(2, "m-1"), (3, "m-1")]
    assert all(kw["stated_only"] and not kw["gated"] for _v, _m, kw in redacted)


async def test_a_memory_version_that_is_the_live_head_again_is_reported_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.redact` refuses the live head: the scrub reports it left, so the step runs
    again rather than passing a census that counts it."""

    async def active(org: str, ns: str, keys: Any) -> list[Any]:
        return []

    async def none_left(*_a: Any, **_kw: Any) -> int:
        return 0

    async def version_ids(org: str, versions: Any) -> dict[Any, str]:
        return {kv: "m-1" for kv in versions}

    async def target(org: str, memory_id: str, version: int) -> Any:
        return SimpleNamespace(redacted_at=None)

    async def redact(org: str, t: Any, version: int, **kw: Any) -> Any:
        return SimpleNamespace(refused_head=version == 3)

    monkeypatch.setattr(sd.records, "active_decision_records", active)
    monkeypatch.setattr(sd.store, "stamp_versions", none_left)
    monkeypatch.setattr(sd.store, "unstamped", none_left)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd.decision_purge, "find_history_target", target)
    monkeypatch.setattr(sd.decision_purge.curation, "redact_version", redact)
    assert await sd.scrub_versions("acme", KEY, {R1: (2, 3)}, redacted_by="erasure") == 1


@pytest.mark.parametrize("left", [0, 1])
async def test_a_proposal_goes_once_the_edges_naming_it_are_stamped(
    monkeypatch: pytest.MonkeyPatch, left: int
) -> None:
    """A mined change stored as a proposal leaves its source's edge naming it: the edge's
    quotes are emptied under the erasure cause before the proposal is deleted, and an
    edge the stamp left keeps the proposal for the next run, which finds it again."""
    calls: list[tuple[Any, ...]] = []

    async def stamp(org: str, key: Any, ids: Any, *, active_id: str | None, cause: str) -> int:
        calls.append(("stamp", list(ids), active_id, cause))
        return 1 - left

    async def unstamped(org: str, key: Any, ids: Any, *, active_id: str | None) -> int:
        return left

    async def delete(org: str, key: Any, ids: Any) -> None:
        calls.append(("delete", list(ids)))

    monkeypatch.setattr(sd.store, "stamp_versions", stamp)
    monkeypatch.setattr(sd.store, "unstamped", unstamped)
    monkeypatch.setattr(sd.purge_store, "delete_proposals", delete)
    assert await sd.delete_proposals("acme", KEY, ["prop-1"]) == left
    stamped = ("stamp", ["prop-1"], None, sd.ERASURE_CAUSE)
    assert calls == ([stamped] if left else [stamped, ("delete", ["prop-1"])])
    calls.clear()
    assert await sd.delete_proposals("acme", KEY, []) == 0 and calls == []


KEY2 = ("eng", "planner", "-", "-", "decision.review")


@pytest.fixture
def census(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"scrub": [], "people": [], "pg": [], "tags": []}

    async def scrub_left(org: str, ns: str, keys: Any, rids: Any, vers: Any, props: Any):
        seen["scrub"].append((list(keys), list(rids), list(vers), list(props)))
        return {"loom.memory_record_fields": 1} if rids else {}

    async def people_left(org: str, ns: str, keys: Any, person_keys: Any) -> dict[str, int]:
        seen["people"].append(list(keys))
        return {"loom.memory": len(keys)} if keys else {}

    async def version_ids(org: str, versions: Any) -> dict[Any, str]:
        return {kv: "m-1" for kv in versions}

    async def text_left(ends: Any, versions: Any) -> dict[str, int]:
        seen["pg"].append((list(ends), list(versions)))
        return {"memory_journal": len(versions)} if versions else {}

    async def tagged_left(org: str, ns: str, keys: Any, tags: Any) -> int:
        seen["tags"].append((list(keys), list(tags)))
        return 1

    monkeypatch.setattr(sd.purge_store, "scrub_left", scrub_left)
    monkeypatch.setattr(sd.purge_store, "people_left", people_left)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd.pg_memory, "text_left", text_left)
    monkeypatch.setattr(sd.pg_memory, "tagged_left", tagged_left)
    return seen


KEPT = [
    Kept(KEY, {R1: (3,)}, ("p1",), clear=False),
    Kept(KEY2, {}, (), clear=True),
]


async def test_the_census_reads_a_page_of_kept_decisions_a_statement(
    census: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    out = await sd.kept_residue("acme", "eng", KEPT, person_keys=KEYS)
    assert out == {"decision_scrub:loom.memory_record_fields": 1, "decision_people:loom.memory": 1}
    assert census["scrub"] == [([KEY[4]], [R1], [(KEY, 3)], [(KEY, "p1")])]
    assert census["people"] == [[KEY2[4]]]
    assert census["pg"] == census["tags"] == []
    monkeypatch.setattr(sd, "PURGE_BATCH", 1)
    await sd.kept_residue("acme", "eng", KEPT, person_keys=KEYS)
    assert len(census["scrub"]) == 3  # one more statement for each page of one


async def test_the_census_counts_what_the_postgres_authority_still_holds(
    census: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await sd.kept_residue("acme", "eng", KEPT, person_keys=KEYS)
    assert out["decision_scrub:pg:memory_journal"] == 1
    assert out["decision_people:pg:memory_current"] == 1
    # The scrubbed version's revision by its memory id, and the cleared key's tags.
    assert census["pg"] == [([], [(("acme", *KEY), "m-1", 3)])]
    assert census["tags"] == [
        ([KEY2[4]], [f"decision:owner:{KEYS[0]}", f"decision:maker:{KEYS[0]}"])
    ]


async def test_the_authoritys_tag_census_counts_the_heads_under_both_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled write stores a kept decision's head in the namespace's derived shadow
    with its people tags, so the census of what a tag clear left on the Postgres
    authority binds both names of the namespace in its one statement. Fails when it binds
    the namespace's name alone: the saga completes while the shadow's head holds the
    person's keys."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        sent.append((sql, args))
        return 2

    monkeypatch.setattr(pg, "fetchval", fetchval)
    tags = [f"decision:owner:{KEYS[0]}"]
    assert await pg_memory.tagged_left("acme", "eng", [KEY[4]], tags) == 2
    [(sql, args)] = sent
    assert "namespace = ANY($2::text[])" in sql
    assert args == ("acme", ["eng", shadow_of("eng")], [KEY[4]], tags)


M1 = "00000000-0000-0000-0000-0000000000b1"


def _version_row(namespace: str, version: int, *, redacted: bool = False) -> str:
    """A memory version of the decision KEY's writer under `namespace`, of the memory M1."""
    at = "'2026-01-03 00:00:00'" if redacted else "NULL"
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_id, version, redacted_at) VALUES"
        f" ('acme', '{namespace}', '{KEY[1]}', '-', '-', '{KEY[4]}', '{M1}', {version}, {at})"
    )


# Fails when the erasure's version read, the scrub's id read or its census binds the
# namespace's name alone: a labelled write moved the decision's row into the derived
# shadow and back, so a memory version there holds an earlier version quoting the person,
# which the scrub never names or redacts and the census passes with.
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_kept_decisions_version_stored_in_the_shadow_is_named_redacted_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept decision's earlier version is held by a memory version under the
    namespace's name (10) and by one under its derived shadow's (30); another there (31) is
    redacted already. The erasure's version read names all three, where a worker's read of
    the namespace names the first alone; the scrub redacts the two it is given, each by
    its id; the census counts the two not yet redacted."""
    shadow = shadow_of(KEY[0])
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _version_row(KEY[0], 10),
        _version_row(shadow, 30),
        _version_row(shadow, 31, redacted=True),
    )
    writer = (*KEY[1:4], KEY[4])
    every = await records.writer_versions("acme", KEY[0], [writer], every_name=True, ch=ch)
    assert sorted(v.version for v in every[writer]) == [10, 30, 31]
    plain = await records.writer_versions("acme", KEY[0], [writer], ch=ch)
    assert sorted(v.version for v in plain[writer]) == [10]
    redacted: list[tuple[str, int]] = []

    async def target(org: str, memory_id: str, version: int) -> Any:
        return SimpleNamespace(redacted_at=None)

    async def redact(org: str, t: Any, version: int, **kw: Any) -> Any:
        redacted.append((kw["memory_id"], version))
        return SimpleNamespace(refused_head=False)

    monkeypatch.setattr(purge_store, "_default_client", lambda: ch)
    monkeypatch.setattr(decision_purge, "find_history_target", target)
    monkeypatch.setattr(decision_purge.curation, "redact_version", redact)
    left = await decision_purge.redact_decision_versions(
        "acme", KEY, [10, 30], reason="erasure", redacted_by="erasure"
    )
    assert (left, redacted) == (0, [(M1, 10), (M1, 30)])
    held = [(KEY, 10), (KEY, 30), (KEY, 31)]
    assert await purge_store.scrub_left("acme", KEY[0], [], [], held, [], ch=ch) == {
        "loom.memory_versions": 2
    }
