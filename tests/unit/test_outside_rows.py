"""`loom.speaker_outside_rows` over its production table on clickhouse-local: a record
reads back every field, rows are found by any of the person's hashes in the namespaces
asked, two erasures that leave the same row keep their own hashes, a mark writes the next
version with every column carried, a namespace erasure deletes its rows, a preview lists
the rows where its caller administers and counts the rest, and a later confirmation over
the stored rows purges a decision whose source a rewrite emptied, on the runs recorded.

A defect these fail on: a column a mark drops or a read misbinds, a row found by another
person's hash or in a namespace not asked, one erasure's record overwriting another's, a
marked row listed again, a namespace erasure that leaves a row, a row listed where its
caller does not administer, or a judgement that reads only the source's current words."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.erasure.app import speaker_outside, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import label_hashes, person_hash
from server.erasure.store import derived_rows, outside_rows
from server.erasure.store.outside_rows import Left, OutsideRow
from server.erasure.store.speaker_items import key_text
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.unit import speaker_world as sw
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = sw.ORG
E1 = "3f1c2b7e-0d4e-4c55-9a7b-2f1e8c0d9a11"
E2 = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"
E3 = "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20"
ANA = [person_hash(ORG, "email", sw.EMAIL)]
BEN = [person_hash(ORG, "email", "ben@acme.com")]
RUNS = sm.text_run_hashes(ORG, [sw.SHIP])
DECISION = (
    "ops",
    EXTRACTOR_AGENT,
    "-",
    "-",
    "ship-friday",
)
DECISION_KEY = key_text(DECISION)
DOC_KEY = derived_rows.document_key("wiki", "wiki://acme/notes")
KINDS = ("decision", "document", "memory", "shadow")
MIRROR = "acl-0123456789abcdef01234567"


class _TypedCH(KeptCH):
    """KeptCH that reads each inserted row by its table's column types: inference cannot
    type an empty array."""

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: Any = None,
        *,
        required_columns: Any = frozenset(),
    ) -> None:
        database, name = table.split(".")
        described = await self.query_all(
            "SELECT name, type FROM system.columns WHERE database = {db:String}"
            " AND table = {t:String}",
            {"db": database, "t": name},
        )
        types = {r["name"]: r["type"] for r in described}
        for r in rows:
            cols = ", ".join(r)
            structure = ", ".join(f"{c} {types[c]}" for c in r).replace("'", "\\'")
            data = json.dumps(r, default=str)
            await self.execute(
                f"INSERT INTO {table} ({cols}) SELECT {cols}"
                f" FROM format(JSONEachRow, '{structure}', $${data}$$)"
            )


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return _TypedCH(tmp_path, ddl("speaker_outside_rows"))


def _left(ns: str, key: str, kind: str = "decision", basis: str = "quotes") -> Left:
    return Left(ns, key, kind, basis, RUNS if basis == "quotes" else frozenset())


async def _found(ch: KeptCH, person: list[str], **kw: Any) -> list[OutsideRow]:
    nss = kw.pop("namespaces", None)
    return await outside_rows.for_person(
        ORG, nss, person, kinds=kw.pop("kinds", KINDS), limit=kw.pop("limit", 100), ch=ch, **kw
    )


async def test_a_record_reads_back_every_field(ch: KeptCH) -> None:
    await outside_rows.record(
        ORG,
        E1,
        [_left("ops", DECISION_KEY), _left("wiki", DOC_KEY, "document", "names")],
        ANA,
        ch=ch,
    )
    rows = await _found(ch, ANA)
    assert [replace(r, recorded_at=None) for r in rows] == [
        OutsideRow("ops", DECISION_KEY, E1, "decision", "quotes", tuple(ANA), tuple(sorted(RUNS))),
        OutsideRow("wiki", DOC_KEY, E1, "document", "names", tuple(ANA), ()),
    ]
    assert all(r.recorded_at is not None for r in rows)
    [stored] = await ch.query_all("SELECT * FROM loom.speaker_outside_rows WHERE namespace = 'ops'")
    assert set(stored) == set(outside_rows.COLUMNS)
    assert sw.EMAIL not in json.dumps(stored, default=str)


async def test_rows_are_found_by_the_persons_hashes_in_the_namespaces_and_kinds_asked(
    ch: KeptCH,
) -> None:
    names = label_hashes(ORG, ["Ana Ruiz"])
    await outside_rows.record(
        ORG,
        E1,
        [_left("ops", DECISION_KEY), _left("wiki", DOC_KEY, "document")],
        ANA + names,
        ch=ch,
    )
    assert await _found(ch, BEN) == []
    assert [r.namespace for r in await _found(ch, names)] == ["ops", "wiki"]
    assert [r.namespace for r in await _found(ch, ANA, namespaces=["wiki"])] == ["wiki"]
    assert [r.kind for r in await _found(ch, ANA, kinds=("decision",))] == ["decision"]
    assert await _found(ch, ANA, namespaces=[]) == []
    assert await outside_rows.for_person("globex", None, ANA, kinds=KINDS, limit=9, ch=ch) == []


async def test_two_erasures_that_leave_one_row_keep_their_own_hashes(ch: KeptCH) -> None:
    await outside_rows.record(ORG, E1, [_left("ops", DECISION_KEY, basis="names")], ANA, ch=ch)
    await outside_rows.record(ORG, E2, [_left("ops", DECISION_KEY)], ANA, ch=ch)
    await outside_rows.record(ORG, E3, [_left("ops", DECISION_KEY)], BEN, ch=ch)
    assert sorted(r.erasure_id for r in await _found(ch, ANA)) == sorted([E1, E2])
    assert [r.erasure_id for r in await _found(ch, BEN)] == [E3]
    # A preview lists and counts the row once, quoting since one erasure found it quoting.
    assert await outside_rows.counts(ORG, None, ANA, ch=ch) == {"ops": 1}
    assert await outside_rows.listed(ORG, ["ops"], ANA, limit=10, ch=ch) == [
        outside_rows.Listed("ops", DECISION_KEY, "decision", "quotes")
    ]


async def test_a_read_pages_past_the_last_key(ch: KeptCH) -> None:
    keys = [key_text(("ops", EXTRACTOR_AGENT, "-", "-", f"k{i}")) for i in range(3)]
    await outside_rows.record(ORG, E1, [_left("ops", k) for k in keys], ANA, ch=ch)
    await outside_rows.record(ORG, E2, [_left("ops", keys[0])], ANA, ch=ch)
    seen: list[tuple[str, str, str]] = []
    after = None
    while page := await _found(ch, ANA, limit=1, after=after):
        seen += [r.key for r in page]
        after = page[-1].key
    # Each row once, in key order: ClickHouse orders the erasure ids as UUIDs.
    assert sorted(seen) == sorted([("ops", k, E1) for k in keys] + [("ops", keys[0], E2)])
    assert [k[1] for k in seen] == sorted(k[1] for k in seen)


async def test_a_mark_writes_the_next_version_with_every_column_carried(ch: KeptCH) -> None:
    await outside_rows.record(
        ORG, E1, [_left("ops", DECISION_KEY), _left("wiki", DOC_KEY, "document")], ANA, ch=ch
    )
    read = "SELECT * FROM loom.speaker_outside_rows FINAL WHERE row_key = {k:String}"
    [before] = await ch.query_all(read, {"k": DECISION_KEY})
    assert await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E1)], E2, ch=ch) == 1
    [after] = await ch.query_all(read, {"k": DECISION_KEY})
    assert after["removed_by"] == E2 and after["version"] > before["version"]
    assert {k: v for k, v in after.items() if k not in ("removed_by", "version")} == {
        k: v for k, v in before.items() if k not in ("removed_by", "version")
    }
    assert [r.namespace for r in await _found(ch, ANA)] == ["wiki"]
    assert await outside_rows.counts(ORG, None, ANA, ch=ch) == {"wiki": 1}
    # Idempotent: a resume marks nothing again.
    assert await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E1)], E3, ch=ch) == 0
    [again] = await ch.query_all(read, {"k": DECISION_KEY})
    assert again["removed_by"] == E2


async def test_a_namespace_erasure_deletes_its_rows_judged_or_not(ch: KeptCH) -> None:
    await outside_rows.record(
        ORG, E1, [_left("ops", DECISION_KEY), _left("wiki", DOC_KEY, "document")], ANA, ch=ch
    )
    await outside_rows.record(ORG, E2, [_left("ops", DECISION_KEY)], BEN, ch=ch)
    await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E2)], E3, ch=ch)
    assert await outside_rows.delete_namespace(ORG, "ops", ch=ch) == 3
    rows = await ch.query_all("SELECT namespace FROM loom.speaker_outside_rows")
    assert [r["namespace"] for r in rows] == ["wiki"]


async def test_a_preview_lists_the_rows_where_its_caller_administers_and_counts_the_rest(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    memo = derived_rows.memory_key_text("memory", ("wiki", "bot", "-", "-", "notes/ship"))
    vault = key_text(("vault", EXTRACTOR_AGENT, "-", "-", "hidden"))
    await outside_rows.record(ORG, E1, [_left("ops", DECISION_KEY)], ANA, ch=ch)
    await outside_rows.record(
        ORG, E2, [_left("wiki", memo, "memory", "names"), _left("vault", vault)], ANA, ch=ch
    )
    person = sm.ClearPerson.of([sw.EMAIL], [], [])

    async def may_admin(ns: str) -> bool:
        return ns != "vault"

    found = await speaker_outside.preview(ORG, person, None, may_admin)
    assert [(r.kind, r.namespace, r.key, r.basis) for r in found.rows] == [
        ("decision", "ops", "ship-friday", "quotes"),
        ("memory", "wiki", "notes/ship", "names"),
    ]
    assert found.more == 1
    # A namespace admin's preview reads only the namespaces it searches.
    scoped = await speaker_outside.preview(ORG, person, ["ops"], may_admin)
    assert ([r.namespace for r in scoped.rows], scoped.more) == (["ops"], 0)
    # Another person's preview finds none of them.
    other = sm.ClearPerson.of(["ben@acme.com"], [], [])
    assert await speaker_outside.preview(ORG, other, None, may_admin) == (
        speaker_outside.PreviewRows(rows=[], more=0)
    )


async def test_a_per_item_row_is_judged_later_and_never_listed_or_counted(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row stored in a mirror or whose label carries items is shown only to a requester
    its lists admit, which this table cannot check: a later confirmation reads it, a
    preview neither lists nor counts it, and a mark keeps it per-item."""
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    shadow = derived_rows.memory_key_text("shadow", ("wiki~derived", "bot", "-", "-", "s"))
    per_item = Left("wiki", shadow, "shadow", "quotes", RUNS, per_item=True, mirror_line=MIRROR)
    await outside_rows.record(ORG, E1, [per_item, _left("wiki", DOC_KEY, "document")], ANA, ch=ch)
    found = {r.row_key: (r.per_item, r.mirror_line) for r in await _found(ch, ANA)}
    assert found == {shadow: (True, MIRROR), DOC_KEY: (False, "")}
    assert await outside_rows.counts(ORG, None, ANA, ch=ch) == {"wiki": 1}
    assert [r.row_key for r in await outside_rows.listed(ORG, ["wiki"], ANA, limit=9, ch=ch)] == [
        DOC_KEY
    ]
    person = sm.ClearPerson.of([sw.EMAIL], [], [])

    async def may_admin(ns: str) -> bool:
        return True

    shown = await speaker_outside.preview(ORG, person, None, may_admin)
    assert ([r.key for r in shown.rows], shown.more) == (["wiki://acme/notes"], 0)
    await outside_rows.mark_removed(ORG, [("wiki", shadow, E1)], E2, ch=ch)
    [marked] = await ch.query_all(
        "SELECT per_item, mirror_line, removed_by FROM loom.speaker_outside_rows FINAL"
        " WHERE row_key = {k:String}",
        {"k": shadow},
    )
    assert (marked["per_item"], marked["mirror_line"], marked["removed_by"]) == (1, MIRROR, E2)


async def test_a_row_stored_in_a_mirror_is_never_listed_or_counted_whatever_its_flag(
    ch: KeptCH,
) -> None:
    """A build before the per-item flag records a mirror's row with `per_item` = 0: a
    preview neither lists nor counts it, and a later confirmation still reads it."""
    memo = derived_rows.memory_key_text("memory", (MIRROR, "bot", "-", "-", "copied"))
    await outside_rows.record(ORG, E1, [_left(MIRROR, memo, "memory")], ANA, ch=ch)
    assert [(r.namespace, r.per_item) for r in await _found(ch, ANA)] == [(MIRROR, False)]
    assert await outside_rows.counts(ORG, None, ANA, ch=ch) == {}
    assert await outside_rows.listed(ORG, [MIRROR], ANA, limit=9, ch=ch) == []


async def test_a_later_confirmation_purges_a_decision_its_sources_rewrite_emptied(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier namespace admin's erasure left the decision in ops with the runs of the
    person's words in its source; the source was rewritten since, so only those runs show
    the decision quotes the person when an admin of ops confirms."""
    real = {n: getattr(outside_rows, n) for n in ("record", "for_person", "mark_removed")}
    world = sw.World().install(monkeypatch)
    for name, fn in real.items():
        monkeypatch.setattr(outside_rows, name, fn)
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    run = sw.run_of(sw.stored(sw.request(namespaces=["ops"])))
    await outside_rows.record(
        ORG, E2, [_left("ops", DECISION_KEY)], speaker_outside.person_hashes(run.person), ch=ch
    )
    world.decision_texts[DECISION] = [f"Decided: {sw.SHIP}"]
    world.stored_keys.add(DECISION)
    assert await speaker_saga.step_decisions(run) == 1
    assert world.purged_keys == [[DECISION]]
    [row] = await ch.query_all("SELECT removed_by FROM loom.speaker_outside_rows FINAL")
    assert row["removed_by"] == sw.ERASURE_ID
    assert await outside_rows.counts(ORG, None, speaker_outside.person_hashes(run.person)) == {}
