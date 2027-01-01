"""memory.redact deletes the derived facts stated beside the text it scrubs.

`memory.bulk_set` stamps each row of `loom.derived_facts` with the content hash of the
memory row its entry wrote. A redaction deletes the facts at the redacted version's
identity and key that carry the hash of its text, under whichever memory of the key and
whichever version they were stated, and those that name no text: no hash. No fact goes
while the key's live head still holds the redacted text; a redaction of the copy that is
left deletes them. The facts stated beside any other text of the key stay, the live
head's among them, and so do those of another key and those of another writer's row
under the key, so the aggregate over the facts counts no operand of the scrubbed text and
every operand the redaction left. A repeat finds nothing to delete. The cases run the
statements on clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, NamedTuple

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.api.models_crud import MemoryRedactInput, MemoryRedactOutput
from server.memory.app import curation
from server.memory.app import retrieval as ms
from server.memory.app.triple_projections import write_derived_facts
from server.memory.store import redaction
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.test_profile_redaction import _Head, _redact_setup, _StatefulLocalCH

_FACTS_TABLE = (ddl("derived_facts"),)
# The memory whose versions the cases redact, another memory the key `spend` held, and
# the id of the rows under another key or writer.
_MID = "00000000-0000-0000-0000-0000000000d1"
_BETWEEN_MID = "00000000-0000-0000-0000-0000000000d3"
_OTHER_MID = "00000000-0000-0000-0000-0000000000d2"
_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
# The text the cases redact, the text of an older version and the text of the live head.
_TEXT = "I bought a Trek bike."
_OLDER = "I ride an old bike."
_LIVE = "I sold the bike."
_SHA = sha256_value(_TEXT)
# What a version stored without a content hash holds for one.
_NO_HASH = "0"


def _redact(version: int, memory_id: str = _MID) -> MemoryRedactInput:
    return MemoryRedactInput(org="o", memory_id=memory_id, version=version, reason="pii")


class _Fact(NamedTuple):
    """One operand a bulk write states: who wrote it (the user or the session a write
    names; one that names neither stores `-` for both), under which key, the memory id and
    the version of the row its entry wrote ('' and 0 for an entry that wrote none), the
    entry's text, the operand's object and amount, and whether a redaction of version 2 of
    `spend` keeps it."""

    who: dict[str, str]
    key: str
    memory_id: str
    version: int
    text: str
    object: str
    amount: float
    kept: bool = True


_FACTS = (
    # an older version, with other text
    _Fact({}, "spend", _MID, 1, _OLDER, "old saddle", 30.0),
    # the version the redaction names
    _Fact({}, "spend", _MID, 2, _TEXT, "trek bike", 540.0, kept=False),
    # a version of another memory of the key, with the redacted text
    _Fact({}, "spend", _BETWEEN_MID, 3, _TEXT, "bike rack", 120.0, kept=False),
    # a later copy of the redacted text
    _Fact({}, "spend", _MID, 4, _TEXT, "bike lock", 40.0, kept=False),
    # a fact whose writer named no row
    _Fact({}, "spend", "", 0, _TEXT, "tyre pump", 15.0, kept=False),
    # the live head, with other text
    _Fact({}, "spend", _MID, 5, _LIVE, "helmet", 60.0),
    # another key of the writer, with the redacted text
    _Fact({}, "gear", _OTHER_MID, 2, _TEXT, "tent", 300.0),
    # another user's row and another session's, each with the redacted text
    _Fact({"user_id": "u2"}, "spend", _OTHER_MID, 2, _TEXT, "kayak", 900.0),
    _Fact({"session_id": "s9"}, "spend", _OTHER_MID, 3, _TEXT, "pannier bag", 80.0),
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
        entry = _BulkSetEntry(memory_key=fact.key, value=fact.text, derived=[operand])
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


def _memory_row(
    table: str, who: dict[str, str], key: str, mid: str, version: int, text: str, sha: str = ""
) -> str:
    """A version of `key` under the memory `mid` that holds `text`, with its content hash
    or with `sha` in its place, at the identity a bulk write of `who` stores its row
    under: the write's own agent, user and session."""
    at = _write(who, _BulkSetEntry(memory_key=key, value=text))
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version) VALUES "
        f"('{at.org}', '{at.namespace}', '{at.agent}', '{at.user_id}', '{at.session_id}', "
        f"'{key}', 'semantic', '{json.dumps(text)}', '{mid}', '{sha or sha256_value(text)}', "
        f"{version})"
    )


def _spend(*versions: tuple[str, int, str], sha: str = "") -> list[str]:
    """The `versions` (memory id, version, text) of `spend` of the writer that names no
    user, in the table of heads and in the history."""
    return [
        _memory_row(table, {}, "spend", mid, version, text, sha)
        for table in ("memory", "memory_versions")
        for mid, version, text in versions
    ]


# `spend` of the writer that names no user: other text, the redacted text, a version of
# another memory the key held, with the redacted text too, a copy of the redacted text,
# then the live head with other text again. The other rows are live heads.
_MEMORY_ROWS = (
    *_spend(
        (_MID, 1, _OLDER),
        (_MID, 2, _TEXT),
        (_BETWEEN_MID, 3, _TEXT),
        (_MID, 4, _TEXT),
        (_MID, 5, _LIVE),
    ),
    _memory_row("memory", {}, "gear", _OTHER_MID, 2, _TEXT),
    _memory_row("memory", {"user_id": "u2"}, "spend", _OTHER_MID, 2, _TEXT),
    _memory_row("memory", {"session_id": "s9"}, "spend", _OTHER_MID, 3, _TEXT),
)


def _head_at(
    monkeypatch: pytest.MonkeyPatch, version: int, sha: str, memory_id: str = _MID
) -> None:
    """`spend` read at its live head, with the refusals and again after the versions are
    stamped: `version` of the memory `memory_id`, whose content hash is `sha`."""
    import server.memory.store as memory_repo

    class _LiveHead(_Head):
        agent = "a"
        user_id = "-"
        memory_key = "spend"

    _LiveHead.memory_id, _LiveHead.version, _LiveHead.content_sha256 = memory_id, version, sha

    async def head(*_a: Any, **_k: Any) -> _LiveHead:
        return _LiveHead()

    async def heads(*_a: Any, **_k: Any) -> list[_LiveHead]:
        return [_LiveHead()]  # the key's head under its own name alone

    monkeypatch.setattr(memory_repo, "live_heads_of_key", heads)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)


async def _ready(
    monkeypatch: pytest.MonkeyPatch,
    *,
    memory_rows: Sequence[str] = _MEMORY_ROWS,
    facts: Sequence[_Fact] = _FACTS,
    head: tuple[Any, ...] = (5, sha256_value(_LIVE)),
) -> tuple[_StatefulLocalCH, list[dict[str, Any]]]:
    """A client that holds `memory_rows` and `facts`, with memory.redact's other lookups
    stubbed (`_redact_setup`) and `spend` read at its live `head` (`_head_at`'s version,
    content hash and memory id); and the fact rows as their writer built them."""
    ch = _redact_setup(monkeypatch)
    _head_at(monkeypatch, *head)
    rows = await _fact_rows(facts)
    ch.setup += [*memory_rows, *_stored(rows)]
    return ch, rows


def _fact_deletes(
    monkeypatch: pytest.MonkeyPatch, ch: _StatefulLocalCH
) -> list[tuple[str, dict[str, Any]]]:
    """The statements the client executes on `loom.derived_facts` from now on, each with
    its parameters."""
    sent: list[tuple[str, dict[str, Any]]] = []
    execute = ch.execute

    async def keeping(sql: str, params: Any = None, *, settings: Any = None) -> None:
        if "loom.derived_facts" in sql:
            sent.append((sql, dict(params or {})))
        await execute(sql, params, settings=settings)

    monkeypatch.setattr(ch, "execute", keeping)
    return sent


async def _counted(ch: _StatefulLocalCH) -> list[str]:
    """The objects of the operands the aggregate over the namespace's bike purchases
    counts, sorted."""
    out = await ms.fetch_derived_aggregate(
        ch,
        org="o",
        namespace="n",
        category="bikes",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert out is not None and out["count"] == len(out["items"])
    return sorted(item["object"] for item in out["items"])


async def _left(ch: _StatefulLocalCH) -> list[str]:
    """The objects of the facts the table holds, sorted."""
    rows = await ch.query_all("SELECT object FROM loom.derived_facts ORDER BY object")
    return [r["object"] for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_aggregate_counts_no_operand_stated_beside_the_scrubbed_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The aggregate judges an operand by the memory at its key, which is live after a
    redaction of an older version. Fails when it still counts the operand the redacted
    version stated, the one a later copy of its text stated, the one another memory of
    the key stated beside the same text or the one that names no row, or when it loses an
    operand of the live head, of an older version with other text, of another key or of
    another writer's row under the key."""
    ch, _rows = await _ready(monkeypatch)
    assert await _counted(ch) == sorted(f.object for f in _FACTS)

    out = await curation.handle_memory_redact(_redact(2))

    assert out.redacted
    assert await _counted(ch) == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_deletes_the_facts_once_at_the_identity_their_writer_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The redaction sends one lightweight delete to `loom.derived_facts`. Its parameters
    are the identity and key the fact writer stored for the redacted version's write (a
    write that names no user and no session stores `-` for both, as its memory row does)
    and the content hash of the redacted version, which the writer stored on its fact:
    no memory id and no version. A repeat counts no fact and sends no delete."""
    ch, rows = await _ready(monkeypatch)
    sent = _fact_deletes(monkeypatch, ch)

    assert (await curation.handle_memory_redact(_redact(2))).redacted

    [(sql, bound)] = sent
    assert sql.startswith("DELETE FROM loom.derived_facts\nWHERE ")
    assert sql.endswith("\nSETTINGS lightweight_deletes_sync = 2")
    named = next(r for r in rows if r["object"] == "trek bike")
    assert tuple(bound[p] for p in ("org", "ns", "a", "u", "s", "k")) == tuple(
        named[c] for c in _IDENTITY
    )
    assert (named["user_id"], named["session_id"]) == ("-", "-")
    assert bound["sha"] == named["content_sha256"] == _SHA
    assert sorted(bound) == sorted(("org", "ns", "a", "u", "s", "k", "sha"))
    assert await _left(ch) == _KEPT

    sent.clear()
    assert (await curation.handle_memory_redact(_redact(2))).redacted
    assert sent == []
    assert await _left(ch) == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_of_the_last_copy_of_a_text_deletes_the_facts_an_older_copy_stated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Version 1 states an operand, and a pin copies its text to version 2, the head,
    which states none. A redaction of version 1 deletes no fact, the one of no row
    neither: the head serves their text. The key then takes other text, and a redaction
    of version 2 scrubs the last copy of the first text and deletes the facts stated
    beside it. Fails when a redaction deletes the facts of the versions it scrubs: the
    operand of version 1 is stated by no version the second redaction scrubs, so the
    aggregate counts it with its text gone from every version."""
    stated = (
        _Fact({}, "spend", _MID, 1, _TEXT, "trek bike", 540.0),
        _Fact({}, "spend", "", 0, _TEXT, "tyre pump", 15.0),
    )
    ch, _rows = await _ready(
        monkeypatch,
        memory_rows=_spend((_MID, 1, _TEXT), (_MID, 2, _TEXT)),
        facts=stated,
        head=(2, _SHA),
    )

    assert (await curation.handle_memory_redact(_redact(1))).redacted
    assert await _counted(ch) == ["trek bike", "tyre pump"]

    head = _Fact({}, "spend", _MID, 3, _LIVE, "helmet", 60.0)
    ch.setup += [*_spend((_MID, 3, _LIVE)), *_stored(await _fact_rows([head]))]
    _head_at(monkeypatch, 3, sha256_value(_LIVE))
    assert (await curation.handle_memory_redact(_redact(2))).redacted

    assert await _counted(ch) == ["helmet"]
    assert await _left(ch) == ["helmet"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_deletes_the_facts_an_earlier_memory_of_the_key_stated_beside_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory states an operand at version 1; the key is deleted and written again with
    the same text, which takes another memory id at version 2, the head. A redaction of
    version 1 deletes no fact: the key's head serves their text, under whichever memory
    id. The key then takes other text, and a redaction of version 2 scrubs the last copy
    of the first text and deletes the fact the earlier memory stated beside it. Fails
    when the purge names the redacted memory's id: no redaction of the second memory
    names the first, so the aggregate counts its operand with the text gone from the
    key."""
    stated = (_Fact({}, "spend", _MID, 1, _TEXT, "trek bike", 540.0),)
    ch, _rows = await _ready(
        monkeypatch,
        memory_rows=_spend((_MID, 1, _TEXT), (_BETWEEN_MID, 2, _TEXT)),
        facts=stated,
        head=(2, _SHA, _BETWEEN_MID),
    )

    assert (await curation.handle_memory_redact(_redact(1))).redacted
    assert await _counted(ch) == ["trek bike"]

    head = _Fact({}, "spend", _BETWEEN_MID, 3, _LIVE, "helmet", 60.0)
    ch.setup += [*_spend((_BETWEEN_MID, 3, _LIVE)), *_stored(await _fact_rows([head]))]
    _head_at(monkeypatch, 3, sha256_value(_LIVE), _BETWEEN_MID)
    assert (await curation.handle_memory_redact(_redact(2, _BETWEEN_MID))).redacted

    assert await _counted(ch) == ["helmet"]
    assert await _left(ch) == ["helmet"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_deletes_the_facts_a_later_version_stated_beside_the_same_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memory holds a text, then another, then the first again, each stated with an
    operand, below a head with a fourth text. A redaction of version 1 scrubs that
    version alone, since the run of its copies ends at version 2, and deletes the facts
    stated beside its text at version 1 and at version 3: the facts follow the text.
    Fails when the purge matches the versions the redaction scrubs, which leaves the
    operand of version 3 counted."""
    stated = (
        _Fact({}, "spend", _MID, 1, _TEXT, "trek bike", 540.0),
        _Fact({}, "spend", _MID, 2, _OLDER, "old saddle", 30.0),
        _Fact({}, "spend", _MID, 3, _TEXT, "bike lock", 40.0),
        _Fact({}, "spend", _MID, 4, _LIVE, "helmet", 60.0),
    )
    versions = tuple((f.memory_id, f.version, f.text) for f in stated)
    ch, _rows = await _ready(
        monkeypatch, memory_rows=_spend(*versions), facts=stated, head=(4, sha256_value(_LIVE))
    )

    assert (await curation.handle_memory_redact(_redact(1))).redacted

    scrubbed = await ch.query_all(
        "SELECT toUInt32(version) AS version FROM loom.memory_versions "
        "WHERE memory_key = 'spend' AND redacted_at IS NOT NULL"
    )
    assert [r["version"] for r in scrubbed] == [1]
    assert await _counted(ch) == ["helmet", "old saddle"]
    assert await _left(ch) == ["helmet", "old saddle"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_version_with_no_content_hash_deletes_the_facts_of_no_row_under_a_like_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The redacted version and the live head were both stored without a content hash,
    so both hold the same placeholder for one. The redaction deletes the key's facts of
    no row and keeps the fact the head stated, and its delete binds no hash. Fails when
    two placeholders that compare equal read as a head that holds the redacted text,
    which skips the purge, or when the purge binds the placeholder."""
    stated = (
        _Fact({}, "spend", "", 0, _TEXT, "tyre pump", 15.0),
        _Fact({}, "spend", _MID, 2, _LIVE, "helmet", 60.0),
    )
    ch, _rows = await _ready(
        monkeypatch,
        memory_rows=_spend((_MID, 1, _TEXT), (_MID, 2, _LIVE), sha=_NO_HASH),
        facts=stated,
        head=(2, _NO_HASH),
    )
    sent = _fact_deletes(monkeypatch, ch)

    assert (await curation.handle_memory_redact(_redact(1))).redacted

    [(_sql, bound)] = sent
    assert sorted(bound) == sorted(("org", "ns", "a", "u", "s", "k"))
    assert await _left(ch) == ["helmet"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_failed_delete_of_the_facts_stamps_no_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The facts go before a version is stamped: a redaction whose delete of the facts
    fails raises with no version stamped. Fails when the stamp is made first."""
    import server.memory.store as memory_repo

    ch, _rows = await _ready(monkeypatch)

    async def failing(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("the delete of the facts failed")

    monkeypatch.setattr(memory_repo, "purge_derived_facts", failing)
    with pytest.raises(RuntimeError, match="the delete of the facts failed"):
        await curation.handle_memory_redact(_redact(2))

    stamped = await ch.query_all(
        "SELECT version FROM loom.memory_versions WHERE redacted_at IS NOT NULL"
    )
    assert stamped == []
    assert await _left(ch) == sorted(f.object for f in _FACTS)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("stated_only", [False, True], ids=["derived-row", "kept-decision"])
async def test_a_person_erasures_scrub_deletes_the_facts_before_its_stamp(
    monkeypatch: pytest.MonkeyPatch, stated_only: bool
) -> None:
    """A person erasure scrubs a version through `redact_version` with no lock test, and
    with `stated_only` where it keeps the version's decision: either scrub deletes the
    facts stated beside the text, before it stamps the version. Fails when one of them
    stamps a version after a delete of the facts that failed, or leaves the facts."""
    import server.memory.store as memory_repo

    ch, _rows = await _ready(monkeypatch)
    target = await memory_repo.find_history_target("o", _MID, 2)
    assert target is not None

    async def scrub() -> MemoryRedactOutput:
        return await curation.redact_version(
            "o",
            target,
            2,
            memory_id=_MID,
            reason="person erasure" if stated_only else "person erasure e1",
            redacted_by="erasure",
            gated=False,
            stated_only=stated_only,
        )

    purge = memory_repo.purge_derived_facts

    async def failing(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("the delete of the facts failed")

    stamped = "SELECT version FROM loom.memory_versions WHERE redacted_at IS NOT NULL"
    monkeypatch.setattr(memory_repo, "purge_derived_facts", failing)
    with pytest.raises(RuntimeError, match="the delete of the facts failed"):
        await scrub()
    assert await ch.query_all(stamped) == []

    monkeypatch.setattr(memory_repo, "purge_derived_facts", purge)
    out = await scrub()
    assert out.redacted
    assert await ch.query_all(stamped) != []
    assert await _left(ch) == _KEPT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_version_stored_under_the_labels_name_deletes_no_fact_of_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled row is stored under the key's other name, its label's shadow, and
    writes no fact, so the key's facts are under the name its unlabelled versions are
    stored under. A redaction of a version stored in the shadow counts the facts at that
    name, finds none and sends no delete: the facts stated under the target stay, those
    beside the same text too. Fails when the purge reads the facts under the target for
    a version it does not hold."""
    labelled = _memory_row("memory_versions", {}, "spend", _OTHER_MID, 6, _TEXT)
    under_target = "('o', 'n', "
    assert labelled.count(under_target) == 1
    ch, _rows = await _ready(
        monkeypatch,
        memory_rows=[*_MEMORY_ROWS, labelled.replace(under_target, "('o', 'n~derived', ")],
    )
    sent = _fact_deletes(monkeypatch, ch)

    # The caller reads no row of the label, so the scrub is answered as a missing version.
    await curation.handle_memory_redact(_redact(6, _OTHER_MID))

    stamped = await ch.query_all(
        "SELECT namespace, version FROM loom.memory_versions WHERE redacted_at IS NOT NULL"
    )
    assert [(r["namespace"], int(r["version"])) for r in stamped] == [("n~derived", 6)]
    assert sent == []
    assert await _left(ch) == sorted(f.object for f in _FACTS)


def _facts_at(facts: Sequence[tuple[str, ...]]) -> list[str]:
    """The facts table and one row a fact: its identity and key and its content hash."""
    values = ", ".join(str((*fact, "user", "buy", "bike")) for fact in facts)
    return [
        *_FACTS_TABLE,
        f"INSERT INTO loom.derived_facts ({', '.join(_IDENTITY)}, content_sha256, subject, "
        f"predicate, object) VALUES {values}",
    ]


def _facts_after(setup: list[str], scrub: redaction.Scrub) -> list[tuple[str, ...]]:
    """The facts of `setup` the scrub's delete leaves, sorted."""
    left = run(
        [*setup, scrub.update_sql()],
        f"SELECT {', '.join(_IDENTITY)}, content_sha256 FROM loom.derived_facts",
        scrub.params,
    )
    return sorted(tuple(r.values()) for r in left)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_scrub_takes_one_text_at_a_key_and_the_keys_facts_of_no_row() -> None:
    """The delete and its count twin select, at one identity and key, the facts stamped
    with the redacted text's hash and those stamped with none. A fact stated beside other
    text at the key stays, and so does every fact that differs in org, namespace, agent,
    user, session or key, stamped with the redacted text's hash or with none."""
    at = ("o", "n", "a", "u1", "s1", "k")
    scrub = redaction.derived_fact_scrub(at, _SHA)
    assert (scrub.table, scrub.update) == ("loom.derived_facts", "DELETE FROM loom.derived_facts")
    elsewhere = [(*at[:i], "other", *at[i + 1 :]) for i in range(len(at))]
    taken = ("", _SHA)
    facts = [
        *((*at, stamp) for stamp in taken),
        (*at, sha256_value(_OLDER)),
        *((*other, stamp) for other in elsewhere for stamp in taken),
    ]
    setup = _facts_at(facts)
    assert run(setup, scrub.count_sql(), scrub.params) == [{"n": 2}]
    assert _facts_after(setup, scrub) == sorted(
        fact for fact in facts if fact[:6] != at or fact[6] not in taken
    )
    assert run([*setup, scrub.update_sql()], scrub.count_sql(), scrub.params) == [{"n": 0}]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("sha", ["", _NO_HASH, "A" * 64], ids=["empty", "placeholder", "not-hex"])
def test_the_scrub_of_a_version_with_no_content_hash_takes_only_the_facts_of_no_row(
    sha: str,
) -> None:
    """A version stored without a real content hash names no text: the scrub selects the
    key's facts of no row and binds no hash. Fails when it binds what the version holds
    for a hash, which a fact stored with the same value would match."""
    at = ("o", "n", "a", "u1", "s1", "k")
    scrub = redaction.derived_fact_scrub(at, sha)
    assert sorted(scrub.params) == sorted(("org", "ns", "a", "u", "s", "k"))
    kept = sorted({(*at, _SHA), (*at, sha or _SHA)})
    setup = _facts_at([(*at, ""), *kept])
    assert run(setup, scrub.count_sql(), scrub.params) == [{"n": 1}]
    assert _facts_after(setup, scrub) == kept
