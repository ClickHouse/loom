"""The two reads behind an evidence export's links and chunks, as real SQL on
clickhouse-local over the production `loom.memory`: `hidden_keys` hides a key only when no
row it is judged by is read (its live rows, else its newest deleted one), and names the keys
a live row holds, and `withheld_writer_keys` withholds a writer's key when any row it is
judged by is not read. A row stored with '' for no user answers as '-', and the writer read
groups both spellings as one writer. Both answer a shadow key's rows of every writer but the
caller as one row, which `own` judges as another writer's. `hidden_keys` also names, of
each namespace a key is stored in, whether the caller reads every row there (`whole`), and
`rows_read` which rows named by namespace, id and key it reads: the two judge the hits a
search trace row lists. `read_chunks` answers every chunk at the ids a trace row lists, and
whether the caller reads it, over the production `loom.memory_chunks`, and
`read_entity_summaries` whether the caller reads every summary of each entity over the
production `loom.entity_summaries`."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.core import label_scope, per_item_scope
from server.core.ch_params import chunks
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory.store import ReadChunk, WriterKey, reads
from tests.unit.clickhouse_local import CLICKHOUSE, VECTOR, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# A removal the caller does not hold: a row of the target that carries it is left out.
_LAPSED = "ops#1:public"
_SHADOW = shadow_of("team")
_AT = datetime(2026, 10, 1, 10)


def _stored(
    user: str,
    session: str,
    key: str,
    *,
    namespace: str = "team",
    removed: tuple[str, ...] = (),
    label_set_id: int = 0,
    gone: bool = False,
    version: int = 1,
    actor: str = "",
    memory_id: str = "",
) -> dict[str, Any]:
    return {
        **({"memory_id": UUID(memory_id)} if memory_id else {}),
        "org": "acme",
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "session_id": session,
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"{key} of {user or 'no user'}",
        "version": version,
        "created_at": _AT,
        "tombstoned_at": _AT if gone else None,
        "label_set_id": label_set_id,
        "reach_removed": list(removed),
        "actor": actor,
    }


_ROWS = [
    # Two users at `prefs`: u2's row carries the removal.
    _stored("u1", "s1", "prefs"),
    _stored("u2", "s1", "prefs", removed=(_LAPSED,)),
    # Two users at `shared` under one label set, each its own writer.
    _stored("u1", "s1", "shared", actor="sa:one"),
    _stored("u2", "s2", "shared", actor="sa:two"),
    # One writer's rows of `plan` in two sessions.
    _stored("u1", "s1", "plan"),
    _stored("u1", "s2", "plan"),
    # No user, stored as '' and as '-': the '' row carries the removal.
    _stored("", "s1", "notes", removed=(_LAPSED,)),
    _stored("-", "s2", "notes"),
    # No user under both spellings and one label set.
    _stored("", "s1", "draft"),
    _stored("-", "s2", "draft"),
    # Only a row with the removal, only a shadow row of a set the caller does not read, a
    # shadow row of one it reads, and only a deleted row.
    _stored("u2", "s2", "lapsed", removed=(_LAPSED,)),
    _stored("u1", "s1", "labelled", namespace=_SHADOW, label_set_id=9),
    _stored("u1", "s1", "derived", namespace=_SHADOW, label_set_id=7),
    _stored("u1", "s1", "gone", gone=True),
    # Only a deleted shadow row of a set the caller does not read; such a row beside a live
    # row it reads; and a deleted row it reads below a newer deleted one it does not.
    _stored("u1", "s1", "secret", namespace=_SHADOW, label_set_id=9, gone=True),
    _stored("u1", "s1", "revived", namespace=_SHADOW, label_set_id=9, gone=True, version=2),
    _stored("u2", "s2", "revived"),
    _stored("u1", "s1", "redone", gone=True),
    _stored("u2", "s2", "redone", namespace=_SHADOW, label_set_id=9, gone=True, version=2),
]
# Every key a row holds, a deleted row's included, and a digest's key, which none holds.
_KEYS = [*dict.fromkeys(r["memory_key"] for r in _ROWS), "summary:s1"]


class _Answers(KeptCH):
    """A `KeptCH` that keeps the rows each read answered."""

    answers: list[list[dict[str, Any]]]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append(rows)
        return rows


@pytest.fixture
async def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Answers:
    """The rows in a kept database, read by a caller that reads label set 7 of the shadow
    and not 9, and does not hold `_LAPSED`."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={_SHADOW: (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        assert list(targets) == ["team"]
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)
    ch = _Answers(tmp_path, ddl("memory"))
    ch.answers = []
    await ch.insert("loom.memory", _ROWS)
    return ch


async def _withheld(ch: _Answers, *asked: WriterKey) -> set[WriterKey]:
    return await reads.withheld_writer_keys("acme", "team", asked, ch=ch)  # type: ignore[arg-type]


async def test_a_key_is_hidden_when_no_row_it_is_judged_by_is_read(local: _Answers) -> None:
    found = await reads.hidden_keys("acme", "team", _KEYS, ch=local)  # type: ignore[arg-type]
    # Neither the deleted rows' keys nor the digest's is a live row's; a key whose rows are
    # all deleted is hidden by the newest of them, and a live row outranks a deleted one.
    live = set(_KEYS) - {"gone", "secret", "redone", "summary:s1"}
    assert found[:2] == ({"lapsed", "labelled", "secret", "redone"}, live)
    # Of a key it keeps, the rows the caller reads: not `prefs`' row with the removal.
    read = {
        k: [(r["namespace"], list(r["reach_removed"])) for r in found.read[k]]
        for k in ("prefs", "derived")
    }
    assert read == {"prefs": [("team", [])], "derived": [(_SHADOW, [])]}
    # `shared`'s rows of two users and writers, under one label set, answer as one row:
    # only a shadow row is judged by its writer.
    (answer,) = local.answers[-1:]
    assert [r["memory_key"] for r in answer].count("shared") == 1
    # Of each namespace a key is stored in, live or deleted, whether every row there is
    # read: a deleted row the caller reads is, one it does not read beside a live row it
    # reads is not, and a key no row holds is stored nowhere.
    assert found.whole == {
        ("team", "prefs"): False,
        ("team", "shared"): True,
        ("team", "plan"): True,
        ("team", "notes"): False,
        ("team", "draft"): True,
        ("team", "lapsed"): False,
        (_SHADOW, "labelled"): False,
        (_SHADOW, "derived"): True,
        ("team", "gone"): True,
        (_SHADOW, "secret"): False,
        (_SHADOW, "revived"): False,
        ("team", "revived"): True,
        ("team", "redone"): True,
        (_SHADOW, "redone"): False,
    }


async def test_keys_past_one_form_field_are_judged_in_one_statement(local: _Answers) -> None:
    """Fails when the key read binds its keys a form field at a time, so a page of many
    keys takes one statement per 64 KiB of them, or when the keys it takes in one table
    answer otherwise than a short list does: the stored keys among thousands that no row
    holds are judged as they are alone."""
    stored = await reads.hidden_keys("acme", "team", _KEYS, ch=local)  # type: ignore[arg-type]
    many = [*_KEYS, *(f"unheld:{n:06d}" for n in range(8_000))]
    assert sum(1 for _ in chunks(many)) > 1
    local.answers.clear()
    found = await reads.hidden_keys("acme", "team", many, ch=local)  # type: ignore[arg-type]
    assert len(local.answers) == 1
    assert found == stored


async def test_keys_taken_whole_answer_at_most_their_ceiling_of_rows(
    local: _Answers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of keys sent whole serves an answer past its ceiling, which is
    `_KEY_ROWS_EACH` rows for each key sent, and never under `_KEY_LABELS_MAX`: a row left
    out of such an answer could hide a key the caller reads, or show one it does not."""
    rows = await reads.hidden_keys("acme", "team", _KEYS, ch=local)  # type: ignore[arg-type]
    answered = len(local.answers[-1])
    assert answered > 1

    async def read(floor: int, each: int) -> Any:
        monkeypatch.setattr(reads, "_KEY_LABELS_MAX", floor)
        monkeypatch.setattr(reads, "_KEY_ROWS_EACH", each)
        return await reads.hidden_keys("acme", "team", _KEYS, ch=local)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="label rows"):
        await read(answered - 1, 0)
    assert await read(answered, 0) == rows
    assert await read(1, -(-answered // len(_KEYS))) == rows


_ID = "00000000-0000-0000-0000-0000000000{:02d}".format


async def test_a_named_row_is_read_while_every_row_of_its_id_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `rows_read` reads a row named by an id, a key or a namespace no row holds
    together, one whose label set or removal the caller does not hold, or one of an id two
    rows share, one of which the caller does not read; or misses a row it reads, live or
    deleted, in the target or the shadow, whatever it reads of the other rows at the key.
    An id that is no UUID is not read, and no row asked reads nothing."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={_SHADOW: (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)
    ch = _Answers(tmp_path, ddl("memory"))
    ch.answers = []
    await ch.insert(
        "loom.memory",
        [
            _stored("u1", "s1", "prefs", memory_id=_ID(1)),
            _stored("u2", "s1", "prefs", removed=(_LAPSED,), memory_id=_ID(2)),
            _stored("u1", "s1", "prefs", namespace=_SHADOW, label_set_id=7, memory_id=_ID(3)),
            _stored("u1", "s2", "prefs", namespace=_SHADOW, label_set_id=9, memory_id=_ID(4)),
            _stored("u1", "s1", "gone", gone=True, memory_id=_ID(5)),
            _stored("u1", "s1", "twin", memory_id=_ID(6)),
            _stored("u2", "s2", "twin", removed=(_LAPSED,), memory_id=_ID(6)),
        ],
    )
    asked = [
        ("team", _ID(1), "prefs"),
        ("team", _ID(2), "prefs"),
        (_SHADOW, _ID(3), "prefs"),
        (_SHADOW, _ID(4), "prefs"),
        ("team", _ID(5), "gone"),
        ("team", _ID(6), "twin"),
        ("team", _ID(1), "plan"),
        (_SHADOW, _ID(1), "prefs"),
        ("team", _ID(9), "prefs"),
        ("team", "not-an-id", "prefs"),
    ]
    found = await reads.rows_read("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    assert found == {
        ("team", _ID(1), "prefs"),
        (_SHADOW, _ID(3), "prefs"),
        ("team", _ID(5), "gone"),
    }
    assert len(ch.answers) == 1
    assert await reads.rows_read("acme", "team", [("team", "not-an-id", "k")], ch=ch) == set()  # type: ignore[arg-type]
    assert len(ch.answers) == 1


async def test_a_writers_key_is_withheld_when_any_of_its_rows_is_not_read(
    local: _Answers,
) -> None:
    writers = [
        WriterKey("a", "u1", "prefs"),
        WriterKey("a", "u2", "prefs"),
        WriterKey("a", "u1", "plan"),
        WriterKey("a", "u2", "shared"),
        WriterKey("a", "-", "notes"),
        WriterKey("a", "-", "draft"),
        WriterKey("a", "u1", "gone"),
        WriterKey("a", "u1", "secret"),
        WriterKey("a", "u1", "redone"),
        WriterKey("a", "u2", "revived"),
    ]
    # The '' row of `notes` is bound by the '-' key and answers as '-'; a writer's key whose
    # rows are all deleted is judged by the newest of them.
    assert await _withheld(local, *writers) == {
        WriterKey("a", "u2", "prefs"),
        WriterKey("a", "-", "notes"),
        WriterKey("a", "u1", "secret"),
    }
    # `draft`'s '' and '-' rows, and u1's rows of `plan` in two sessions, each under one
    # label set, answer as one row.
    (answer,) = local.answers[-1:]
    found = [(r["uid"], r["memory_key"]) for r in answer]
    assert found.count(("-", "draft")) == 1 and found.count(("u1", "plan")) == 1


_ME = "sa:me"


async def test_a_shadow_keys_other_writers_answer_as_one_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the two reads answer a row per writer of a shadow key, so a key many
    writers hold in a shared shadow fills a slice past `_KEY_LABELS_MAX` and the read
    raises, or when the caller's own row folds into the others', so `own` hides it."""
    held = label_scope.LabelScope(
        targets=("team",),
        shadows={_SHADOW: (9,)},
        per_item={_SHADOW: frozenset({9})},
        own_actor=_ME,
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)
    # Forty writers of `common` beside the caller, one user's rows in as many sessions.
    crowd = [
        _stored("u", f"s{n}", "common", namespace=_SHADOW, label_set_id=9, actor=f"sa:w{n}")
        for n in range(40)
    ]
    ch = _Answers(tmp_path, ddl("memory"))
    ch.answers = []
    await ch.insert(
        "loom.memory",
        [
            *crowd,
            _stored("u", "mine", "common", namespace=_SHADOW, label_set_id=9, actor=_ME),
            _stored("u", "s1", "theirs", namespace=_SHADOW, label_set_id=9, actor="sa:w1"),
        ],
    )
    # Two rows of `common`, one of `theirs`: under the ceiling the slice holds.
    monkeypatch.setattr(reads, "_KEY_LABELS_MAX", 3)
    monkeypatch.setattr(reads, "_KEY_ROWS_EACH", 1)
    with per_item_scope.bound(PerItemScope(Items.NONE, Rows.OWN, own_actor=_ME, counts=True)):
        found = await reads.hidden_keys("acme", "team", ["common", "theirs"], ch=ch)  # type: ignore[arg-type]
        withheld = await _withheld(ch, WriterKey("a", "u", "common"))
    # `own` reads the caller's row of `common` and no other writer's.
    assert found.hidden == {"theirs"} and withheld == {WriterKey("a", "u", "common")}
    # `_judged` names each answer's `row_actor` `actor`.
    keys, writers = ch.answers
    assert sorted((r["memory_key"], r["actor"]) for r in keys) == [
        ("common", ""),
        ("common", _ME),
        ("theirs", ""),
    ]
    assert sorted(r["actor"] for r in writers) == ["", _ME]


def _chunk(
    namespace: str,
    user: str,
    session: str,
    index: int,
    parent: str,
    *,
    label_set_id: int = 0,
    removed: tuple[str, ...] = (),
    gone: bool = False,
) -> str:
    """One chunk row; a deleted one is a tombstone written a minute after the live row."""
    at, tomb = ("2026-10-01 10:01:00", "'2026-10-01 10:01:00'") if gone else (f"{_AT}", "NULL")
    entries = ", ".join(f"'{e}'" for e in removed)
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id,"
        " chunk_index, content_sha256, content, embedding, embedding_model, parent_memory_key,"
        " label_set_id, reach_removed, created_at, tombstoned_at) VALUES ('acme',"
        f" '{namespace}', 'a', '{user}', '{session}', {index}, repeat('a', 64), 'said',"
        f" {VECTOR}, 'm', '{parent}', {label_set_id}, [{entries}], '{at}', {tomb})"
    )


async def test_every_chunk_at_an_id_is_answered_with_whether_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `read_chunks` misses a chunk stored at an id asked in the target or the
    shadow, live or deleted, answers one of another namespace, or says the caller reads
    one whose label set or removal it does not hold, or does not read one it does. A chunk
    stored with '' for no user names its writer as '-'."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={_SHADOW: (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        assert list(targets) == ["team"]
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory_chunks"),
        _chunk("team", "", "memory.set:prefs", 0, "prefs"),
        _chunk("team", "u1", "s1", 3, ""),
        _chunk(_SHADOW, "u1", "memory.set:derived", 0, "derived", label_set_id=7),
        _chunk(_SHADOW, "u1", "memory.set:labelled", 0, "labelled", label_set_id=9),
        _chunk("team", "u2", "s2", 1, "", removed=(_LAPSED,)),
        _chunk("team", "u1", "s3", 0, ""),
        _chunk("team", "u1", "s3", 0, "", gone=True),
        _chunk(_SHADOW, "u1", "s1", 3, "", label_set_id=9),
        _chunk("other", "u1", "s1", 3, ""),
    )
    asked = [
        ("memory.set:prefs", 0),
        ("s1", 3),
        ("memory.set:derived", 0),
        ("memory.set:labelled", 0),
        ("s2", 1),
        ("s3", 0),
        ("s9", 0),
    ]
    found = await reads.read_chunks("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    assert sorted(found) == [
        ReadChunk("memory.set:derived", 0, WriterKey("a", "u1", "derived"), _SHADOW, True),
        ReadChunk("memory.set:labelled", 0, WriterKey("a", "u1", "labelled"), _SHADOW, False),
        ReadChunk("memory.set:prefs", 0, WriterKey("a", "-", "prefs"), "team", True),
        ReadChunk("s1", 3, WriterKey("a", "u1", ""), "team", True),
        ReadChunk("s1", 3, WriterKey("a", "u1", ""), _SHADOW, False),
        ReadChunk("s2", 1, WriterKey("a", "u2", ""), "team", False),
        ReadChunk("s3", 0, WriterKey("a", "u1", ""), "team", True),
    ]


def _entity_summary(
    namespace: str,
    entity: str,
    *,
    label_set_id: int = 0,
    removed: tuple[str, ...] = (),
    gone: bool = False,
    user: str = "u1",
) -> str:
    """One entity summary row; a deleted one is a tombstone written a minute after the
    live row."""
    version, tomb = (2, "'2026-10-01 10:01:00'") if gone else (1, "NULL")
    entries = ", ".join(f"'{e}'" for e in removed)
    return (
        "INSERT INTO loom.entity_summaries (org, namespace, agent, user_id, entity,"
        " summary_text, summary_embedding, embedding_model, embedding_dim, label_set_id,"
        " reach_removed, created_at, tombstoned_at, version) VALUES ('acme',"
        f" '{namespace}', 'a', '{user}', '{entity}', 'said', {VECTOR}, 'm', 3072,"
        f" {label_set_id}, [{entries}], '{_AT}', {tomb}, {version})"
    )


async def test_an_entity_is_read_where_every_summary_of_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `read_entity_summaries` says the caller reads every summary of an entity
    in a namespace where one carries a label set or a removal it does not hold, or does
    not where it reads each, live or deleted, in the target or the shadow, or answers an
    entity no summary is held of there."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={_SHADOW: (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        assert list(targets) == ["team"]
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("entity_summaries"),
        _entity_summary("team", "plain"),
        _entity_summary(_SHADOW, "derived", label_set_id=7),
        _entity_summary(_SHADOW, "labelled", label_set_id=9),
        _entity_summary("team", "removed", removed=(_LAPSED,)),
        _entity_summary("team", "gone"),
        _entity_summary("team", "gone", gone=True),
        _entity_summary("team", "mixed"),
        _entity_summary("team", "mixed", removed=(_LAPSED,), user="u2"),
        _entity_summary("other", "plain", label_set_id=9),
    )
    asked = ["plain", "derived", "labelled", "removed", "gone", "mixed", "absent"]
    found = await reads.read_entity_summaries("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    assert found == {
        ("team", "plain"): True,
        (_SHADOW, "derived"): True,
        (_SHADOW, "labelled"): False,
        ("team", "removed"): False,
        ("team", "gone"): True,
        ("team", "mixed"): False,
    }
    assert await reads.read_entity_summaries("acme", "team", [], ch=ch) == {}  # type: ignore[arg-type]


async def test_a_shadow_holds_a_row_of_another_set_in_the_tables_asked(tmp_path: Path) -> None:
    """Fails when `shadow_holds_other_sets` misses a shadow row of a set outside those given
    in a table asked, a deleted one or an unmerged older version included, or counts one
    of a table not asked, of another namespace or of another org. A list of sets past one
    form field is bound whole, and no table, or one it does not read, is refused."""
    ch = _Answers(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_chunks"),
        ddl("entity_summaries"),
        _chunk(_SHADOW, "u1", "s1", 3, "", label_set_id=9),
        _entity_summary(_SHADOW, "alice", label_set_id=11, gone=True),
        _entity_summary("other~derived", "alice", label_set_id=5),
    )
    ch.answers = []
    # Two inserts, two parts: the newer version of `k` does not replace the older one
    # until a merge.
    older = _stored("u1", "s1", "k", namespace=_SHADOW, label_set_id=13)
    elsewhere = {**_stored("u1", "s1", "k", namespace=_SHADOW, label_set_id=5), "org": "other"}
    await ch.insert("loom.memory", [older, elsewhere])
    await ch.insert(
        "loom.memory", [_stored("u1", "s1", "k", namespace=_SHADOW, label_set_id=7, version=2)]
    )

    async def holds(sets: Any, *tables: str) -> bool:
        return await reads.shadow_holds_other_sets("acme", _SHADOW, sets, tables, ch=ch)  # type: ignore[arg-type]

    memory = reads.SHADOW_ROW_TABLES["key"]
    chunks = reads.SHADOW_ROW_TABLES["chunk"]
    summaries = reads.SHADOW_ROW_TABLES["entity_summary"]
    assert not await holds({7, 13}, memory)
    # The older version of `k` carries 13 until a merge replaces it.
    assert await holds({7}, memory)
    assert not await holds({9}, chunks)
    assert await holds({7, 13}, memory, chunks)
    assert await holds({7, 9, 13}, summaries)
    assert not await holds({7, 9, 11, 13}, memory, chunks, summaries)
    many = set(range(100_000, 120_000)) | {7, 9, 11, 13}
    assert not await holds(many, memory, chunks, summaries)
    assert await holds(many - {11}, memory, chunks, summaries)
    # No table, or one it does not read, is refused before any statement.
    statements = len(ch.answers)
    for tables in ((), ("loom.memory_versions",), (memory, "loom.memory_versions")):
        with pytest.raises(ValueError):
            await holds({7}, *tables)
    assert len(ch.answers) == statements
