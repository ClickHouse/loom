"""`loom.speaker_outside_rows` over its production table on clickhouse-local: a record
reads back every field, rows are found by any of the person's hashes in the namespaces
asked, two erasures that leave the same row keep their own hashes, a mark writes the next
version with the other columns carried and the hashes cleared, a namespace erasure
deletes its rows, a user erasure deletes those whose key names the user and the census
counts none left, a preview lists the rows where its caller administers (a shadow row
only where it reads every namespace of each label the row was left under, a decision
stored in the shadow alike, read past the ones it may not list, a decision recorded under
both names once, whatever its name's alphabet) and counts the rest, and a later confirmation over the stored rows
purges a decision whose source a rewrite emptied, on the runs recorded.

A defect these fail on: a column a mark drops or a read misbinds, a judged row that keeps
the person's hashes, a row found by another person's hash or in a namespace not asked,
one erasure's record overwriting another's, a marked row listed again, a namespace
erasure that leaves a row, a user erasure that leaves a row naming the user or deletes
another's, a row listed where its caller does not administer, two agents' memories of
one key listed alike, a shadow row listed to a caller its label withholds it from or
taking a place in the list, one decision listed or counted twice, or a judgement that
reads only the source's current words."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.app import speaker_outside, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import label_hashes, person_hash
from server.erasure.store import census, derived_rows, outside_rows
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
    document = replace(_left("wiki", DOC_KEY, "document", "names"), label_set_id=3)
    await outside_rows.record(ORG, E1, [_left("ops", DECISION_KEY), document], ANA, ch=ch)
    rows = await _found(ch, ANA)
    assert [replace(r, recorded_at=None) for r in rows] == [
        OutsideRow("ops", DECISION_KEY, E1, "decision", "quotes", tuple(ANA), tuple(sorted(RUNS))),
        OutsideRow("wiki", DOC_KEY, E1, "document", "names", tuple(ANA), (), 3),
    ]
    assert all(r.recorded_at is not None for r in rows)
    [stored] = await ch.query_all("SELECT * FROM loom.speaker_outside_rows WHERE namespace = 'ops'")
    # The writer builds every column the table has.
    assert set(stored) == set(outside_rows._row(ORG, rows[0], 1))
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
    assert await outside_rows.listed(ORG, ["ops"], ANA, kinds=KINDS, limit=10, ch=ch) == [
        outside_rows.Listed("ops", DECISION_KEY, "decision", "quotes", (0,), DECISION_KEY)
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


async def test_a_mark_writes_the_next_version_with_the_hashes_cleared(ch: KeptCH) -> None:
    """The judged row keeps its key, kind, basis, label set and time, and no hash of the
    person or their words, which nothing reads once it is judged."""
    await outside_rows.record(
        ORG, E1, [_left("ops", DECISION_KEY), _left("wiki", DOC_KEY, "document")], ANA, ch=ch
    )
    read = "SELECT * FROM loom.speaker_outside_rows FINAL WHERE row_key = {k:String}"
    [before] = await ch.query_all(read, {"k": DECISION_KEY})
    assert before["person_sha256"] and before["runs_sha256"]
    assert await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E1)], E2, ch=ch) == 1
    [after] = await ch.query_all(read, {"k": DECISION_KEY})
    assert after["removed_by"] == E2 and after["version"] > before["version"]
    assert (after["person_sha256"], after["runs_sha256"]) == ([], [])
    changed = ("removed_by", "version", "person_sha256", "runs_sha256")
    assert {k: v for k, v in after.items() if k not in changed} == {
        k: v for k, v in before.items() if k not in changed
    }
    assert [r.namespace for r in await _found(ch, ANA)] == ["wiki"]
    assert await outside_rows.counts(ORG, None, ANA, ch=ch) == {"wiki": 1}
    # Idempotent: a resume marks nothing again.
    assert await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E1)], E3, ch=ch) == 0
    [again] = await ch.query_all(read, {"k": DECISION_KEY})
    assert again["removed_by"] == E2


class _InexactCH(_TypedCH):
    """A server whose profile turns off FINAL's exact mode for skip indexes: a statement
    keeps it only by sending it."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        off = {"use_skip_indexes_if_final": 1, "use_skip_indexes_if_final_exact_mode": 0}
        kw["settings"] = {**off, **(kw.get("settings") or {})}
        return await super().query_all(sql, params, **kw)


async def test_a_marked_row_stays_judged_where_the_profile_turns_exact_mode_off(
    tmp_path: Path,
) -> None:
    """A mark clears the person's hashes, so the bloom index skips its granule: without
    exact mode FINAL reads the older unjudged version, and a later preview would list and
    judge the row again. Fails when a read by the person's hashes leaves the mode to the
    server's default."""
    ch = _InexactCH(tmp_path, ddl("speaker_outside_rows"))
    await outside_rows.record(ORG, E1, [_left("ops", DECISION_KEY)], ANA, ch=ch)
    assert await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E1)], E2, ch=ch) == 1
    assert await _found(ch, ANA) == []
    assert await outside_rows.counts(ORG, None, ANA, ch=ch) == {}
    assert await outside_rows.listed(ORG, ["ops"], ANA, kinds=KINDS, limit=9, ch=ch) == []


async def test_a_record_written_again_at_its_first_version_stays_below_a_later_mark(
    ch: KeptCH,
) -> None:
    """A replay after a restore writes the row at the version it was first written at:
    a later erasure's mark still wins, and the row reads as first recorded."""
    first = 1_766_000_000_123_456_789
    await outside_rows.record(ORG, E1, [_left("ops", DECISION_KEY)], ANA, version=first, ch=ch)
    read = "SELECT * FROM loom.speaker_outside_rows FINAL WHERE row_key = {k:String}"
    [before] = await ch.query_all(read, {"k": DECISION_KEY})
    at = datetime.fromtimestamp(first // 1_000_000 / 1_000, UTC).replace(tzinfo=None)
    assert before["version"] == first
    assert str(before["recorded_at"]).startswith(at.isoformat(sep=" ", timespec="milliseconds"))
    await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E1)], E2, ch=ch)
    await outside_rows.record(ORG, E1, [_left("ops", DECISION_KEY)], ANA, version=first, ch=ch)
    [after] = await ch.query_all(read, {"k": DECISION_KEY})
    assert after["removed_by"] == E2
    assert await _found(ch, ANA) == []


async def test_a_namespace_erasure_deletes_its_rows_judged_or_not(ch: KeptCH) -> None:
    await outside_rows.record(
        ORG, E1, [_left("ops", DECISION_KEY), _left("wiki", DOC_KEY, "document")], ANA, ch=ch
    )
    await outside_rows.record(ORG, E2, [_left("ops", DECISION_KEY)], BEN, ch=ch)
    await outside_rows.mark_removed(ORG, [("ops", DECISION_KEY, E2)], E3, ch=ch)
    assert await outside_rows.delete_namespace(ORG, "ops", ch=ch) == 3
    rows = await ch.query_all("SELECT namespace FROM loom.speaker_outside_rows")
    assert [r["namespace"] for r in rows] == ["wiki"]


async def test_a_user_erasure_deletes_the_rows_whose_key_names_the_user(ch: KeptCH) -> None:
    """A decision, memory and shadow row of u1, judged or not, go; another user's memory,
    a decision of no user and a document stay, and the census counts none of u1's left."""

    def memory(kind: str, ns: str, user: str, key: str) -> str:
        return derived_rows.memory_key_text(kind, (ns, "bot", user, "s1", key))

    mine = [
        _left("ops", key_text(("ops", EXTRACTOR_AGENT, "u1", "s1", "ship-friday"))),
        _left("wiki", memory("memory", "wiki", "u1", "notes/ship"), "memory"),
        _left("wiki", memory("shadow", "wiki~derived", "u1", "notes/ship"), "shadow"),
    ]
    others = [
        _left("ops", DECISION_KEY),
        _left("wiki", memory("memory", "wiki", "u2", "notes/ship"), "memory"),
        _left("wiki", DOC_KEY, "document"),
    ]
    await outside_rows.record(ORG, E1, [*mine, *others], ANA, ch=ch)
    await outside_rows.mark_removed(ORG, [("ops", mine[0].row_key, E1)], E2, ch=ch)
    [sub] = [s for s in census._CENSUS if s.table == outside_rows.TABLE]

    async def residue() -> int:
        row = await ch.query_one(
            f"SELECT count() AS n FROM {outside_rows.TABLE} WHERE org = {{org:String}}"
            f" AND {sub.predicate('user_id')}",
            {"org": ORG, "uid": "u1"},
        )
        return int((row or {})["n"])

    assert await residue() >= len(mine)  # a merge may fold the marked decision's versions
    assert await outside_rows.delete_user(ORG, "u1", ch=ch) >= len(mine)
    assert await residue() == 0
    rows = await ch.query_all(f"SELECT row_key FROM {outside_rows.TABLE} ORDER BY row_key")
    assert sorted(r["row_key"] for r in rows) == sorted(r.row_key for r in others)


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
    assert [(r.kind, r.namespace, r.key, r.agent, r.basis) for r in found.rows] == [
        ("decision", "ops", "ship-friday", EXTRACTOR_AGENT, "quotes"),
        ("memory", "wiki", "notes/ship", "bot", "names"),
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


async def test_a_preview_tells_two_memories_of_one_key_apart_by_their_identity(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two agents' memories of one key in a namespace, both left outside: each listed with
    the agent, user and session its row key holds; a document with none."""
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    bot = derived_rows.memory_key_text("memory", ("wiki", "bot", "-", "-", "notes/ship"))
    scribe = derived_rows.memory_key_text("memory", ("wiki", "scribe", "u1", "s1", "notes/ship"))
    left = [_left("wiki", bot, "memory"), _left("wiki", scribe, "memory")]
    await outside_rows.record(ORG, E1, [*left, _left("wiki", DOC_KEY, "document")], ANA, ch=ch)

    async def may_admin(ns: str) -> bool:
        return True

    person = sm.ClearPerson.of([sw.EMAIL], [], [])
    found = await speaker_outside.preview(ORG, person, ["wiki"], may_admin)
    assert [(r.kind, r.key, r.agent, r.user_id, r.session_id) for r in found.rows] == [
        ("document", "wiki://acme/notes", "", "", ""),
        ("memory", "notes/ship", "bot", "-", "-"),
        ("memory", "notes/ship", "scribe", "u1", "s1"),
    ]


async def test_a_preview_lists_a_shadow_row_only_where_each_label_it_was_left_under_reads(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin of wiki reads every namespace of label 7 but not of label 9: a shadow row
    left under 9, or under 7 by one erasure and 9 by another, is counted, never listed."""
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    shadow = "wiki~derived"
    readable = derived_rows.memory_key_text("shadow", (shadow, "bot", "-", "-", "notes/a"))
    hidden = derived_rows.memory_key_text("shadow", (shadow, "bot", "-", "-", "notes/b"))
    left = [
        replace(_left("wiki", readable, "shadow"), label_set_id=7),
        replace(_left("wiki", hidden, "shadow"), label_set_id=9),
    ]
    await outside_rows.record(ORG, E1, left, ANA, ch=ch)

    async def scope(org: str, namespaces: Any) -> Any:
        return SimpleNamespace(shadows={shadow: frozenset({7})})

    async def may_admin(ns: str) -> bool:
        return True

    monkeypatch.setattr(speaker_outside.label_scope, "scope", scope)
    monkeypatch.setattr(speaker_outside.auth_context, "current_auth", lambda: object())
    person = sm.ClearPerson.of([sw.EMAIL], [], [])
    found = await speaker_outside.preview(ORG, person, ["wiki"], may_admin)
    assert [(r.kind, r.namespace, r.key) for r in found.rows] == [("shadow", "wiki", "notes/a")]
    assert found.more == 1
    await outside_rows.record(ORG, E2, [replace(left[0], label_set_id=9)], ANA, ch=ch)
    again = await speaker_outside.preview(ORG, person, ["wiki"], may_admin)
    assert (again.rows, again.more) == ([], 2)


async def test_a_preview_lists_a_decision_stored_in_the_shadow_only_where_its_label_reads(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision a labelled write stored in the derived shadow is recorded under its
    namespace with the shadow's name in its row key and the row's label set: an admin of
    ops who reads every namespace of label 7 but not of label 9 is listed the one left
    under 7, by its namespace and key, and counted the other."""
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    shadow = "ops~derived"
    readable = key_text((shadow, EXTRACTOR_AGENT, "-", "-", "ship-friday"))
    hidden = key_text((shadow, EXTRACTOR_AGENT, "-", "-", "demo-monday"))
    left = [
        replace(_left("ops", readable), label_set_id=7),
        replace(_left("ops", hidden), label_set_id=9),
    ]
    await outside_rows.record(ORG, E1, left, ANA, ch=ch)

    async def scope(org: str, namespaces: Any) -> Any:
        return SimpleNamespace(shadows={shadow: frozenset({7})})

    async def may_admin(ns: str) -> bool:
        return True

    monkeypatch.setattr(speaker_outside.label_scope, "scope", scope)
    monkeypatch.setattr(speaker_outside.auth_context, "current_auth", lambda: object())
    person = sm.ClearPerson.of([sw.EMAIL], [], [])
    found = await speaker_outside.preview(ORG, person, ["ops"], may_admin)
    assert [(r.kind, r.namespace, r.key) for r in found.rows] == [
        ("decision", "ops", "ship-friday")
    ]
    assert found.more == 1


async def test_a_decision_recorded_under_both_names_is_listed_and_counted_once(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One erasure recorded a decision under the namespace's name; a labelled write then
    moved it into the derived shadow, where a later erasure recorded it under label 7. A
    preview lists it once, where its caller reads label 7, and counts it once, as the
    later confirmation judges it once (`_decision_of`); one who does not read label 7 is
    listed neither record. Fails when the two row keys are listed or counted apart."""
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    shadow = "ops~derived"
    here = key_text(("ops", EXTRACTOR_AGENT, "-", "-", "ship-friday"))
    apart = key_text((shadow, EXTRACTOR_AGENT, "-", "-", "ship-friday"))
    other = key_text(("ops", EXTRACTOR_AGENT, "-", "-", "demo-monday"))
    await outside_rows.record(ORG, E1, [_left("ops", here), _left("ops", other)], ANA, ch=ch)
    await outside_rows.record(ORG, E2, [replace(_left("ops", apart), label_set_id=7)], ANA, ch=ch)
    readable: set[int] = {7}

    async def scope(org: str, namespaces: Any) -> Any:
        return SimpleNamespace(shadows={shadow: frozenset(readable)})

    async def may_admin(ns: str) -> bool:
        return True

    monkeypatch.setattr(speaker_outside.label_scope, "scope", scope)
    monkeypatch.setattr(speaker_outside.auth_context, "current_auth", lambda: object())
    assert await outside_rows.counts(ORG, ["ops"], ANA, ch=ch) == {"ops": 2}
    person = sm.ClearPerson.of([sw.EMAIL], [], [])
    found = await speaker_outside.preview(ORG, person, ["ops"], may_admin)
    assert [(r.kind, r.namespace, r.key) for r in found.rows] == [
        ("decision", "ops", "demo-monday"),
        ("decision", "ops", "ship-friday"),
    ]
    assert found.more == 0
    readable.clear()
    hidden = await speaker_outside.preview(ORG, person, ["ops"], may_admin)
    assert [r.key for r in hidden.rows] == ["demo-monday"] and hidden.more == 1


async def test_a_decision_under_a_name_whose_key_text_escapes_is_listed_once_at_its_key(
    ch: KeptCH,
) -> None:
    """An existing namespace may have a name of another alphabet, which a key's JSON
    escapes: its decision recorded under it and under its shadow is counted and listed
    once, by the shadow's key and label set, at the key text the namespace's record has;
    an agent whose name ends as a shadow's does is not read as one. Fails when the listed
    key is built by encoding the name again."""
    ns = "Team/\u00dcn\u00ef"
    here = key_text((ns, EXTRACTOR_AGENT, "-", "-", "ship"))
    apart = key_text((f"{ns}~derived", EXTRACTOR_AGENT, "-", "-", "ship"))
    odd = key_text((ns, "bot~derived", "-", "-", "ship"))
    await outside_rows.record(ORG, E1, [_left(ns, here), _left(ns, odd)], ANA, ch=ch)
    await outside_rows.record(ORG, E2, [replace(_left(ns, apart), label_set_id=7)], ANA, ch=ch)
    assert await outside_rows.counts(ORG, [ns], ANA, ch=ch) == {ns: 2}
    rows = await outside_rows.listed(ORG, [ns], ANA, kinds=["decision"], limit=10, ch=ch)
    assert sorted((r.row_key, r.label_set_ids, r.cursor) for r in rows) == sorted(
        [(apart, (7,), here), (odd, (0,), odd)]
    )


async def test_rows_the_caller_may_not_list_take_no_place_in_the_list(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a list of two: the shadow rows whose label the caller cannot read come first
    in key order, and the preview reads past them to list two rows it can, counting the
    rest."""
    monkeypatch.setattr(outside_rows, "_default_client", lambda: ch)
    monkeypatch.setattr(speaker_outside, "LISTED_MAX", 2)
    shadow = "wiki~derived"

    def row(key: str, label: int) -> Left:
        text = derived_rows.memory_key_text("shadow", (shadow, "bot", "-", "-", key))
        return replace(_left("wiki", text, "shadow"), label_set_id=label)

    left = [row(f"notes/{k}", 9) for k in "ab"] + [row(f"notes/{k}", 7) for k in "cde"]
    await outside_rows.record(ORG, E1, left, ANA, ch=ch)

    async def scope(org: str, namespaces: Any) -> Any:
        return SimpleNamespace(shadows={shadow: frozenset({7})})

    async def may_admin(ns: str) -> bool:
        return True

    monkeypatch.setattr(speaker_outside.label_scope, "scope", scope)
    monkeypatch.setattr(speaker_outside.auth_context, "current_auth", lambda: object())
    person = sm.ClearPerson.of([sw.EMAIL], [], [])
    found = await speaker_outside.preview(ORG, person, ["wiki"], may_admin)
    assert [r.key for r in found.rows] == ["notes/c", "notes/d"]
    assert found.more == 3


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
    listed = await outside_rows.listed(ORG, ["wiki"], ANA, kinds=KINDS, limit=9, ch=ch)
    assert [r.row_key for r in listed] == [DOC_KEY]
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
    assert await outside_rows.listed(ORG, [MIRROR], ANA, kinds=KINDS, limit=9, ch=ch) == []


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
