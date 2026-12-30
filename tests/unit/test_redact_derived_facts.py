"""memory.redact deletes the derived facts written from the versions it scrubs.

`memory.bulk_set` stamps each row of `loom.derived_facts` with the memory id and the
version of the memory row its operand was written from. A redaction deletes the facts at
the redacted version's identity and key that carry its memory id and a version in the run
it scrubs (the named version through the last later copy of its text), and those that
name no row: version 0 and the zero id. The facts of the key's live head and of an
earlier version stay, and so do those another memory id of the key holds at a version
inside the run, those of another key and those of another writer's row under the key, so
the aggregate over the facts counts no operand of a scrubbed version and every operand of
a version the redaction left. A repeat finds nothing to delete. The cases run the
statements on clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.api.models_crud import MemoryRedactInput
from server.memory.app import curation
from server.memory.app import retrieval as ms
from server.memory.app.triple_projections import write_derived_facts
from server.memory.store import ZERO_UUID, redaction
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, migration, run
from tests.unit.test_profile_redaction import _Head, _redact_setup, _StatefulLocalCH

_FACTS_TABLE = (ddl("derived_facts"), *migration("533_derived_facts_version.sql"))
# The memory whose version 2 the cases redact, another memory the key `spend` held
# between two versions of it, and the id of the rows under another key or writer.
_MID = "00000000-0000-0000-0000-0000000000d1"
_BETWEEN_MID = "00000000-0000-0000-0000-0000000000d3"
_OTHER_MID = "00000000-0000-0000-0000-0000000000d2"
_REDACT = MemoryRedactInput(org="o", memory_id=_MID, version=2, reason="pii")
_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")


class _Fact(NamedTuple):
    """One operand a bulk write states: who wrote it (the user or the session a write
    names; one that names neither stores `-` for both), under which key, the memory id and
    the version of the row its entry wrote ('' and 0 for an entry that wrote none), the
    operand's object and amount, and whether a redaction of version 2 of `spend` keeps
    it."""

    who: dict[str, str]
    key: str
    memory_id: str
    version: int
    object: str
    amount: float
    kept: bool


_FACTS = (
    # an earlier version, with other text
    _Fact({}, "spend", _MID, 1, "old saddle", 30.0, True),
    # the version the redaction names
    _Fact({}, "spend", _MID, 2, "trek bike", 540.0, False),
    # a version of another memory of the key, inside the run the redaction scrubs
    _Fact({}, "spend", _BETWEEN_MID, 3, "bike rack", 120.0, True),
    # a later copy of the redacted text
    _Fact({}, "spend", _MID, 4, "bike lock", 40.0, False),
    # a fact whose writer named no row
    _Fact({}, "spend", "", 0, "tyre pump", 15.0, False),
    # the live head, with other text
    _Fact({}, "spend", _MID, 5, "helmet", 60.0, True),
    # another key of the writer
    _Fact({}, "gear", _OTHER_MID, 2, "tent", 300.0, True),
    # another user's row and another session's
    _Fact({"user_id": "u2"}, "spend", _OTHER_MID, 2, "kayak", 900.0, True),
    _Fact({"session_id": "s9"}, "spend", _OTHER_MID, 3, "pannier bag", 80.0, True),
)
_KEPT = sorted(f.object for f in _FACTS if f.kept)
# Results that name no row, each written under `spend`: nothing inserted, an id with no
# version, and a version with no id (the live head's number, outside every run a
# redaction of the key's history scrubs).
_NAMELESS = (
    _Fact({}, "spend", "", 0, "bell", 5.0, False),
    _Fact({}, "spend", _MID, 0, "mudguard", 20.0, False),
    _Fact({}, "spend", "", 5, "basket", 25.0, False),
)


def _write(who: dict[str, str], *entries: _BulkSetEntry) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(org="o", namespace="n", agent="a", **who, entries=list(entries))


class _Inserted:
    """The client the fact writer inserts through: keeps the rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        assert table == "loom.derived_facts"
        self.rows += rows


async def _fact_rows(facts: Sequence[_Fact] = _FACTS) -> list[dict[str, Any]]:
    """The rows `write_derived_facts` builds for `facts`, one bulk write a fact."""
    held = _Inserted()
    for fact in facts:
        operand = {
            "predicate": "bought",
            "object": fact.object,
            "category": "bikes",
            "numeric_value": fact.amount,
        }
        entry = _BulkSetEntry(memory_key=fact.key, value="v", derived=[operand])
        result = _BulkSetResult(memory_key=fact.key, version=fact.version, memory_id=fact.memory_id)
        await write_derived_facts(_write(fact.who, entry), [result], ch=held)
    return held.rows


def _stored(rows: list[dict[str, Any]]) -> list[str]:
    """One INSERT a fact row, every column the writer gave it."""
    statements = []
    for row in rows:
        cols = ", ".join(row)
        data = json.dumps(row, default=str)
        statements.append(
            f"INSERT INTO loom.derived_facts ({cols}) "
            f"SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
        )
    return statements


def _memory_row(table: str, who: dict[str, str], key: str, mid: str, version: int, sha: str) -> str:
    """A version of `key` under the memory `mid`, at the identity a bulk write of `who`
    stores its row under: the write's own agent, user and session."""
    at = _write(who, _BulkSetEntry(memory_key=key, value="v"))
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version) VALUES "
        f"('{at.org}', '{at.namespace}', '{at.agent}', '{at.user_id}', '{at.session_id}', "
        f"'{key}', 'semantic', '\"text {sha[0]}\"', '{mid}', '{sha}', {version})"
    )


# `spend` of the writer that names no user: other text, the redacted text, a version of
# another memory the key held, a copy of the redacted text, then the live head with other
# text again. The other rows are live heads.
_SPEND = ((_MID, 1, "c"), (_MID, 2, "a"), (_BETWEEN_MID, 3, "e"), (_MID, 4, "a"), (_MID, 5, "b"))
_MEMORY_ROWS = [
    *(
        _memory_row(table, {}, "spend", mid, version, sha * 64)
        for table in ("memory", "memory_versions")
        for mid, version, sha in _SPEND
    ),
    _memory_row("memory", {}, "gear", _OTHER_MID, 2, "d" * 64),
    _memory_row("memory", {"user_id": "u2"}, "spend", _OTHER_MID, 2, "d" * 64),
    _memory_row("memory", {"session_id": "s9"}, "spend", _OTHER_MID, 3, "d" * 64),
]


class _LiveHead(_Head):
    """The live head of `spend`: version 5."""

    agent = "a"
    user_id = "-"
    memory_key = "spend"
    memory_id = _MID
    version = 5
    content_sha256 = "b" * 64


async def _ready(monkeypatch: pytest.MonkeyPatch) -> tuple[_StatefulLocalCH, list[dict[str, Any]]]:
    """A client that holds the memory rows and the facts of the cases, with
    memory.redact's other lookups stubbed (`_redact_setup`) and `spend` read at its live
    head; and the fact rows as their writer built them."""
    import server.memory.store as memory_repo

    ch = _redact_setup(monkeypatch)

    async def head(*_a: Any, **_k: Any) -> _LiveHead:
        return _LiveHead()

    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    rows = await _fact_rows()
    ch.setup += [*_MEMORY_ROWS, *_stored(rows)]
    return ch, rows


async def _counted(ch: _StatefulLocalCH) -> list[str]:
    """The objects of the operands the aggregate over the namespace's bike purchases
    counts, sorted."""
    out = await ms.fetch_derived_aggregate(ch, org="o", namespace="n", category="bikes")
    assert out is not None and out["count"] == len(out["items"])
    return sorted(item["object"] for item in out["items"])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_aggregate_counts_no_operand_of_a_scrubbed_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The aggregate judges an operand by the memory at its key, which is live after a
    redaction of an older version. Fails when it still counts the operand the redacted
    version stated, the one a later copy of its text stated or the one that names no
    row, or when it loses an operand of the live head, of an earlier version, of another
    memory of the key inside the run, of another key or of another writer's row under the
    key."""
    ch, _rows = await _ready(monkeypatch)
    assert await _counted(ch) == sorted(f.object for f in _FACTS)

    out = await curation.handle_memory_redact(_REDACT)

    assert out.redacted
    assert await _counted(ch) == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_deletes_the_facts_once_at_the_identity_their_writer_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The redaction sends one lightweight delete to `loom.derived_facts`. Its parameters
    are the identity and key the fact writer stored for the redacted version's write (a
    write that names no user and no session stores `-` for both, as its memory row does),
    the redacted memory's id and the run of its versions the redaction scrubs. A repeat
    counts no fact and sends no delete."""
    ch, rows = await _ready(monkeypatch)
    sent: list[tuple[str, dict[str, Any]]] = []
    execute = ch.execute

    async def keeping(sql: str, params: Any = None, *, settings: Any = None) -> None:
        sent.append((sql, dict(params or {})))
        await execute(sql, params, settings=settings)

    monkeypatch.setattr(ch, "execute", keeping)

    assert (await curation.handle_memory_redact(_REDACT)).redacted

    [(sql, bound)] = [s for s in sent if "loom.derived_facts" in s[0]]
    assert sql.startswith("DELETE FROM loom.derived_facts\nWHERE ")
    assert sql.endswith("\nSETTINGS lightweight_deletes_sync = 2")
    named = next(r for r in rows if r["object"] == "trek bike")
    assert tuple(bound[p] for p in ("org", "ns", "a", "u", "s", "k")) == tuple(
        named[c] for c in _IDENTITY
    )
    assert (named["user_id"], named["session_id"]) == ("-", "-")
    assert (str(bound["mid"]), bound["v"], bound["last"]) == (_MID, 2, 4)
    left = await ch.query_all("SELECT object FROM loom.derived_facts ORDER BY object")
    assert [r["object"] for r in left] == _KEPT

    sent.clear()
    assert (await curation.handle_memory_redact(_REDACT)).redacted
    assert [s for s in sent if "loom.derived_facts" in s[0]] == []
    left = await ch.query_all("SELECT object FROM loom.derived_facts ORDER BY object")
    assert [r["object"] for r in left] == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_keeps_the_facts_another_memory_of_the_key_holds_inside_its_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key numbers its versions across every memory id it has held, so the run a
    redaction scrubs (version 2 through its later copy, 4) spans version 3, which another
    memory id of the key holds. The scrub names the memory id and leaves that version's
    text; the purge deletes the facts written from the versions the scrub took and keeps
    the fact written from version 3. Fails when the purge takes the run at the key
    alone."""
    ch, _rows = await _ready(monkeypatch)
    of_spend = "memory_key = 'spend' AND user_id = '-' AND session_id = '-'"

    assert (await curation.handle_memory_redact(_REDACT)).redacted

    scrubbed = await ch.query_all(
        "SELECT toString(memory_id) AS memory_id, toUInt32(version) AS version "
        f"FROM loom.memory_versions WHERE {of_spend} AND redacted_at IS NOT NULL "
        "ORDER BY version"
    )
    assert [tuple(r.values()) for r in scrubbed] == [(_MID, 2), (_MID, 4)]
    left = await ch.query_all(
        f"SELECT object FROM loom.derived_facts WHERE {of_spend} ORDER BY object"
    )
    assert [r["object"] for r in left] == ["bike rack", "helmet", "old saddle"]
    stamps = await ch.query_all(
        "SELECT toString(memory_id) AS memory_id, toUInt32(version) AS version "
        f"FROM loom.derived_facts WHERE {of_spend} ORDER BY version"
    )
    assert [tuple(r.values()) for r in stamps] == [(_MID, 1), (_BETWEEN_MID, 3), (_MID, 5)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_fact_whose_writer_named_no_row_goes_with_a_redaction_of_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fact written from a result that names no row is stored with version 0 and the
    zero id, whichever half of the pair the result held, and a redaction of a version of
    its key deletes it. Fails when such a fact keeps the half its result held: a version
    with no id is one no redaction of the key reaches."""
    ch, _rows = await _ready(monkeypatch)
    ch.setup += _stored(await _fact_rows(_NAMELESS))
    named = ", ".join(f"'{fact.object}'" for fact in _NAMELESS)
    stored = await ch.query_all(
        "SELECT object, toString(memory_id) AS memory_id, toUInt32(version) AS version "
        f"FROM loom.derived_facts WHERE object IN ({named}) ORDER BY object"
    )
    assert [tuple(r.values()) for r in stored] == [
        (name, ZERO_UUID, 0) for name in sorted(fact.object for fact in _NAMELESS)
    ]

    assert (await curation.handle_memory_redact(_REDACT)).redacted

    left = await ch.query_all("SELECT object FROM loom.derived_facts ORDER BY object")
    assert [r["object"] for r in left] == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_writer_stamps_the_row_an_entry_wrote_and_none_for_one_that_wrote_nothing(
    tmp_path: Path,
) -> None:
    """`write_derived_facts` stores each fact of an entry under the memory id and the
    version of the row the entry wrote, and under version 0 and the zero id when the
    entry's result names no row: one with no id, with no version or with neither. Fails
    when a written entry's fact lacks either field, or when a fact of an entry that wrote
    nothing carries one."""
    operand = {"predicate": "bought", "category": "bikes"}
    results = [
        _BulkSetResult(memory_key="written", version=7, memory_id=_MID),
        _BulkSetResult(memory_key="nothing", version=0),
        _BulkSetResult(memory_key="no-version", version=0, memory_id=_MID),
        _BulkSetResult(memory_key="no-id", version=7),
    ]
    entries = [
        _BulkSetEntry(
            memory_key=result.memory_key,
            value="v",
            derived=[{**operand, "object": f"{result.memory_key} {n}"} for n in ("one", "two")],
        )
        for result in results
    ]
    ch = KeptCH(tmp_path, *_FACTS_TABLE)

    await write_derived_facts(_write({}, *entries), results, ch=ch)

    stored = await ch.query_all(
        "SELECT memory_key, toString(memory_id) AS memory_id, toUInt32(version) AS version, "
        "toUInt32(count()) AS facts FROM loom.derived_facts GROUP BY ALL ORDER BY memory_key"
    )
    assert [tuple(r.values()) for r in stored] == [
        ("no-id", ZERO_UUID, 0, 2),
        ("no-version", ZERO_UUID, 0, 2),
        ("nothing", ZERO_UUID, 0, 2),
        ("written", _MID, 7, 2),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_scrub_takes_one_memorys_run_at_a_key_and_the_keys_facts_of_no_row() -> None:
    """The delete and its count twin select, at one identity and key, the facts stamped
    with the memory id and a version inside the run, and those stamped 0. A version of
    the memory before the run or after it stays, and so does a version another memory id
    holds inside the run, at its bounds too, and every fact that differs in org,
    namespace, agent, user, session or key, inside the memory's run or of no row."""
    at = ("o", "n", "a", "u1", "s1", "k")
    scrub = redaction.derived_fact_scrub(at, _MID, 5, 7)
    assert (scrub.table, scrub.update) == ("loom.derived_facts", "DELETE FROM loom.derived_facts")
    elsewhere = [(*at[:i], "other", *at[i + 1 :]) for i in range(len(at))]
    stamps = ((ZERO_UUID, 0), (_MID, 6))
    facts = [
        (*at, ZERO_UUID, 0),
        *((*at, _MID, version) for version in (4, 5, 6, 7, 8)),
        *((*at, _OTHER_MID, version) for version in (5, 6, 7)),
        *((*other, *stamp) for other in elsewhere for stamp in stamps),
    ]
    values = ", ".join(str((*fact, "user", "buy", "bike")) for fact in facts)
    setup = [
        *_FACTS_TABLE,
        f"INSERT INTO loom.derived_facts ({', '.join(_IDENTITY)}, memory_id, version, subject, "
        f"predicate, object) VALUES {values}",
    ]
    assert run(setup, scrub.count_sql(), scrub.params) == [{"n": 4}]
    left = run(
        [*setup, scrub.update_sql()],
        f"SELECT {', '.join(_IDENTITY)}, toString(memory_id) AS memory_id, "
        "toUInt32(version) AS version FROM loom.derived_facts",
        scrub.params,
    )
    taken = {(ZERO_UUID, 0), *((_MID, version) for version in (5, 6, 7))}
    assert sorted(tuple(r.values()) for r in left) == sorted(
        fact for fact in facts if fact[:6] != at or fact[6:] not in taken
    )
    assert run([*setup, scrub.update_sql()], scrub.count_sql(), scrub.params) == [{"n": 0}]
