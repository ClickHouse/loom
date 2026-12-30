"""memory.redact deletes the derived facts written from the versions it scrubs.

`memory.bulk_set` stamps each row of `loom.derived_facts` with the version of the memory
row its operand was written from. A redaction deletes the facts at the redacted
version's identity and key whose version lies in the run it scrubs (the named version
through the last later copy of its text) or is 0, the stamp of a fact whose writer named
no version. The facts of the key's live head and of an earlier version stay, and so do
those of another key and of another writer's row under the key, so the aggregate over
the facts counts no operand of a scrubbed version. A repeat finds nothing to delete. The
cases run the statements on clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple

import pytest

from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.api.models_crud import MemoryRedactInput
from server.memory.app import curation
from server.memory.app import retrieval as ms
from server.memory.app.triple_projections import write_derived_facts
from server.memory.store import redaction
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, migration, run
from tests.unit.test_profile_redaction import _Head, _redact_setup, _StatefulLocalCH

_FACTS_TABLE = (ddl("derived_facts"), *migration("533_derived_facts_version.sql"))
# The memory whose version 2 the cases redact, and the ids of the other rows.
_MID = "00000000-0000-0000-0000-0000000000d1"
_OTHER_MID = "00000000-0000-0000-0000-0000000000d2"
_REDACT = MemoryRedactInput(org="o", memory_id=_MID, version=2, reason="pii")
_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")


class _Fact(NamedTuple):
    """One operand a bulk write states: who wrote it (the user or the session a write
    names; one that names neither stores `-` for both), under which key, the version its
    entry wrote, the operand's object and amount, and whether a redaction of version 2 of
    `spend` keeps it."""

    who: dict[str, str]
    key: str
    version: int
    object: str
    amount: float
    kept: bool


_FACTS = (
    _Fact({}, "spend", 1, "old saddle", 30.0, True),  # an earlier version, with other text
    _Fact({}, "spend", 2, "trek bike", 540.0, False),  # the version the redaction names
    _Fact({}, "spend", 3, "bike lock", 40.0, False),  # a later copy of its text
    _Fact({}, "spend", 0, "tyre pump", 15.0, False),  # a fact whose writer named no version
    _Fact({}, "spend", 4, "helmet", 60.0, True),  # the live head, with other text
    _Fact({}, "gear", 2, "tent", 300.0, True),  # another key of the writer
    _Fact({"user_id": "u2"}, "spend", 2, "kayak", 900.0, True),  # another user's row
    _Fact({"session_id": "s9"}, "spend", 3, "pannier bag", 80.0, True),  # another session's
)
_KEPT = sorted(f.object for f in _FACTS if f.kept)


def _write(who: dict[str, str], *entries: _BulkSetEntry) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(org="o", namespace="n", agent="a", **who, entries=list(entries))


class _Inserted:
    """The client the fact writer inserts through: keeps the rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        assert table == "loom.derived_facts"
        self.rows += rows


async def _fact_rows() -> list[dict[str, Any]]:
    """The rows `write_derived_facts` builds for `_FACTS`, one bulk write a fact."""
    held = _Inserted()
    for fact in _FACTS:
        operand = {
            "predicate": "bought",
            "object": fact.object,
            "category": "bikes",
            "numeric_value": fact.amount,
        }
        entry = _BulkSetEntry(memory_key=fact.key, value="v", derived=[operand])
        result = _BulkSetResult(memory_key=fact.key, version=fact.version)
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


# `spend` of the writer that names no user: other text, the redacted text, a copy of it,
# then the live head with other text again. The other rows are live heads.
_MEMORY_ROWS = [
    *(
        _memory_row(table, {}, "spend", _MID, version, sha * 64)
        for table in ("memory", "memory_versions")
        for version, sha in ((1, "c"), (2, "a"), (3, "a"), (4, "b"))
    ),
    _memory_row("memory", {}, "gear", _OTHER_MID, 2, "d" * 64),
    _memory_row("memory", {"user_id": "u2"}, "spend", _OTHER_MID, 2, "d" * 64),
    _memory_row("memory", {"session_id": "s9"}, "spend", _OTHER_MID, 3, "d" * 64),
]


class _LiveHead(_Head):
    """The live head of `spend`: version 4."""

    agent = "a"
    user_id = "-"
    memory_key = "spend"
    memory_id = _MID
    version = 4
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
    version, or when it loses an operand of the live head, of an earlier version, of
    another key or of another writer's row under the key."""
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
    write that names no user and no session stores `-` for both, as its memory row does)
    and the run of versions the redaction scrubs. A repeat counts no fact and sends no
    delete."""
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
    assert (bound["v"], bound["last"]) == (2, 3)
    left = await ch.query_all("SELECT object FROM loom.derived_facts ORDER BY object")
    assert [r["object"] for r in left] == _KEPT

    sent.clear()
    assert (await curation.handle_memory_redact(_REDACT)).redacted
    assert [s for s in sent if "loom.derived_facts" in s[0]] == []
    left = await ch.query_all("SELECT object FROM loom.derived_facts ORDER BY object")
    assert [r["object"] for r in left] == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_scrub_takes_one_keys_run_and_its_facts_with_no_version() -> None:
    """The delete and its count twin select, at one identity and key, the facts stamped
    inside the run and those stamped 0. A version before the run or after it stays, and so
    does every fact that differs in org, namespace, agent, user, session or key, inside
    the run or with no version."""
    at = ("o", "n", "a", "u1", "s1", "k")
    scrub = redaction.derived_fact_scrub(at, 5, 7)
    assert (scrub.table, scrub.update) == ("loom.derived_facts", "DELETE FROM loom.derived_facts")
    elsewhere = [(*at[:i], "other", *at[i + 1 :]) for i in range(len(at))]
    facts = [
        *((*at, version) for version in (0, 4, 5, 6, 7, 8)),
        *((*other, version) for other in elsewhere for version in (0, 6)),
    ]
    values = ", ".join(str((*fact, "user", "buy", "bike")) for fact in facts)
    setup = [
        *_FACTS_TABLE,
        f"INSERT INTO loom.derived_facts ({', '.join(_IDENTITY)}, version, subject, predicate, "
        f"object) VALUES {values}",
    ]
    assert run(setup, scrub.count_sql(), scrub.params) == [{"n": 4}]
    left = run(
        [*setup, scrub.update_sql()],
        f"SELECT {', '.join(_IDENTITY)}, toUInt32(version) AS version FROM loom.derived_facts",
        scrub.params,
    )
    assert sorted(tuple(r.values()) for r in left) == sorted(
        fact for fact in facts if fact[:6] != at or fact[6] in (4, 8)
    )
    assert run([*setup, scrub.update_sql()], scrub.count_sql(), scrub.params) == [{"n": 0}]
