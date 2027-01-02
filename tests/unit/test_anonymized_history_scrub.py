"""The anonymized history scrub (server/memory/workers/anonymized_history.py, over
server/memory/app/anonymize_scrub.py and the statements of
server/memory/store/redaction.py).

Below the shell an `anonymize` expiry wrote, a lap redacts every version in place, with
the history reason and its hash kept, under the shell's name and, where a move left the
key's earlier versions there, under its other name, and deletes the key's operands,
`memory.set` chunks, typed records and cached code answers, and each change whose asks
were all filed on a version below the shell. A row of its own under the key's other name
is left as stored and counted. The shell stays as it is, unless it still holds a column
a redaction clears, which is cleared under its own reason and time, with or after every
unchanged copy above it, under either name; a copy above it that changed such a column
is left as written. What a later head of the key holds again stays, and so do a change
with an ask on the shell or on a later version, another session's chunks, a chunk of a
captured turn, the text above a copy of a shell and the text below a row that holds the
shell's hash with no expired timer below it. A key whose head refuses `delete` is left
whole while it has a version to stamp, a lock set after its page was read holds the
stamp, and a key with nothing to stamp has its deletes repeated. A second lap sends no
statement, a pass inside the rest a stamp left reads nothing, a pass pauses at a full
statement and keeps room for its stamp, a namespace gives a lap one stamp at most, a lap
that ended behind is followed at once by a full one, which also takes a shell that holds
a cleared column a lap went past, a cursor from before a stamp repeats the deletes, and
the cursor names no user, session or key. A key with more versions than one read answers
is stamped over laps. A namespace whose read of candidate keys fails is left to a full
lap, a key that fails alone is stepped past, and neither holds another. The cases run
the statements on clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import authority_copy, ch_params, namespace_write_marks, pg
from server.core.ch import statement_timeout_var
from server.core.hashing import sha256_value
from server.core.vectors.index import state as index_state
from server.memory.app import anonymize_scrub, curation, key_walk
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.expire_reasons import (
    ANONYMIZED_HISTORY_REASON,
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.record_kinds import SET_ASIDE_NOTE
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.domain.sealed_memory import SCRUBBED
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.memory.store import change_requests, reads, redaction
from server.memory.store import decision_moves as decision_move_store
from server.memory.workers import anonymized_history
from server.memory.workers.anonymized_history import Cursor
from server.workers import pass_context, registry
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    KeptCH,
    _output,
    ddl,
    ddl_less_vector_codec,
    view,
)
from tests.unit.test_redact_kind_records import _KEY, _WRITTEN, _fields
from tests.unit.test_redact_kind_records import _OLD as _RECORD
from tests.unit.test_redacted_operand_sweep import _WRITER, _operands

_MID = "00000000-0000-0000-0000-0000000000e4"
# The second the expiry ran, and the store's clock when the first pass starts.
_T = 1_700_000_000
_NOW_MS = (_T + 600) * 1000
_HOUR_MS = 3_600_000
_OLD = "I bought a Trek bike."
_OLDER = "I ride an old bike."
_LIVE = "I sold the bike."
# A text long enough to be cut into `memory.set` chunks.
_LONG = " ".join(f"Line {i} of the note about the bikes in the shed." for i in range(120))
_OTHER_LONG = _LONG.replace("bikes", "tents")
_NONE = {"keys_paid": 0, "versions_stamped": 0, "locked_skipped": 0}
_PAID = {"keys_paid": 1, "versions_stamped": 0, "locked_skipped": 0}
_GRANULE = 128

# The tables a decision's record is stored in, and the purge of its records as the scrub
# calls it, which the `store` fixture replaces with a recorder.
_RECORD_TABLES = (
    "memory_records",
    "memory_record_versions",
    "memory_record_fields",
    "memory_record_conflicts",
    "decision_proposals",
)
_PURGE_KIND_RECORDS = curation.purge_kind_records

clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _version(
    namespace: str,
    key: str,
    version: int,
    text: str | None,
    *,
    timer: bool = False,
    stamp: str | None = None,
    at: int = _T,
    who: tuple[str, str, str] = _WRITER,
    org: str = "o",
    **more: str,
) -> str:
    """A version of `key`. With a `text`: as written, or with `stamp` as a redaction of
    that reason at `at` leaves it. With none: the shell an `anonymize` expiry wrote at
    `at`, under the expiry's reason or `stamp`. `timer`: the version carries an
    `anonymize` timer that ran out a minute before `_T`. `more`: other columns, as SQL."""
    agent, user, session = who
    shell = text is None
    stamped = shell or stamp is not None
    value = json.dumps(ANONYMIZED_VALUE) if shell else REDACTED_VALUE if stamp else json.dumps(text)
    columns = {
        "org": f"'{org}'",
        "namespace": f"'{namespace}'",
        "agent": f"'{agent}'",
        "user_id": f"'{user}'",
        "session_id": f"'{session}'",
        "memory_key": f"'{key}'",
        "memory_type": "'semantic'",
        "value": f"'{value}'",
        "memory_id": f"'{_MID}'",
        "content_sha256": f"'{ANONYMIZED_SHA if shell else sha256_value(text)}'",
        "version": str(version),
        "redacted_at": f"toDateTime({at})" if stamped else "NULL",
        "redaction_reason": f"'{stamp or ANONYMIZED_REASON}'" if stamped else "''",
        "on_expire": "'anonymize'" if timer else "''",
        "expires_at": f"toDateTime({_T - 60})" if timer else "NULL",
    } | more
    return (
        f"INSERT INTO loom.memory_versions ({', '.join(columns)}) "
        f"VALUES ({', '.join(columns.values())})"
    )


def _moved(namespace: str, key: str, version: int, text: str) -> str:
    """The tombstone a write that moved `key` to its other name left under `namespace`:
    a copy of the row it deleted there, which held `text`."""
    return _version(
        namespace,
        key,
        version,
        text,
        tombstoned_at=f"toDateTime({_T - 100})",
        source_trace=f"'{SUPERSEDED_TRACE}'",
    )


def _held(*versions: str) -> list[str]:
    """The versions of one key, oldest first, and its head: the last of them."""
    return [*versions, versions[-1].replace("loom.memory_versions ", "loom.memory ", 1)]


def _expired(namespace: str, key: str, *texts: str, **how: Any) -> list[str]:
    """A key whose `texts` an expiry anonymized: a version each, the last with the timer
    that ran out, and the shell as the head."""
    last = len(texts)
    rows = [
        _version(namespace, key, at, text, timer=at == last, **how)
        for at, text in enumerate(texts, 1)
    ]
    return _held(*rows, _version(namespace, key, last + 1, None, **how))


def _chunk(
    namespace: str,
    key: str,
    index: int,
    sha: str,
    *,
    session: str = "",
    who: tuple[str, str, str] = _WRITER,
) -> str:
    """A chunk row whose parent is `key`: of its `memory.set` chunk session, or of the
    captured turn's `session`."""
    agent, user, _session = who
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, "
        "chunk_index, content_sha256, content, embedding_model, parent_memory_key) VALUES "
        f"('o', '{namespace}', '{agent}', '{user}', '{session or set_chunk_session_id(key)}', "
        f"{index}, '{sha}', 'a passage', 'm', '{key}')"
    )


def _chunks_of(namespace: str, key: str, text: str, **how: Any) -> list[str]:
    """The chunk rows a `memory.set` of `text` at `key` writes."""
    cut = sorted(set_chunk_identities(text, "semantic", key))
    assert len(cut) > 1
    return [_chunk(namespace, key, index, sha, **how) for index, sha in cut]


def _answer(key: str, namespace: str = "n") -> str:
    """A cached code.ask answer whose memory excerpts held `key` of `namespace`."""
    return (
        "INSERT INTO loom.code_answers (org, namespace, question_id, question, "
        "embedding_model, answer, memory_namespace, memory_keys) VALUES "
        f"('o', 'code', generateUUIDv4(), 'which bike', 'm', 'the Trek', '{namespace}', "
        f"['{key}'])"
    )


def _request(
    namespace: str,
    key: str,
    *,
    on: int = 1,
    at: int = 1,
    decided: bool = False,
    mark: str = "",
    by: str = "agent:b",
) -> str:
    """A change request on the memory at `key`, asked by `by` on its version `on` and
    stored as the row version `at`; with `decided`, the decision on one, recorded at
    `at`, which names no version of the memory. `mark` names the change: the requests
    and the decision of one change share it."""
    requester, base = ("", 0) if decided else (by, on)
    return (
        "INSERT INTO loom.memory_change_requests (org, namespace, memory_id, fingerprint, "
        "requester, memory_key, agent, user_id, session_id, action, suggested_value, "
        f"base_version, asked_at, version) VALUES ('o', '{namespace}', '{_MID}', "
        f"'{sha256_value(key + mark)}', '{requester}', '{key}', 'a', '-', '-', 'update', "
        f"'a Trek bike', {base}, now64(3), {at})"
    )


def _sent(statements: list[str]) -> list[str]:
    """The head of each statement a pass sent: what it does to which table."""
    return [sql.split("\n")[0].split(" WHERE")[0] for sql in statements]


class _Store:
    """clickhouse-local kept under a path, holding the tables the scrub reads and writes,
    with the store's clock, every statement a pass sent, each read, the write marks and
    purge windows asked for, what the typed record purge was called with, and the
    failures the last pass noted."""

    def __init__(self, path: Path) -> None:
        self.ch = KeptCH(
            path,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("derived_facts"),
            ddl_less_vector_codec("memory_chunks"),
            ddl_less_vector_codec("code_answers"),
            ddl("memory_change_requests"),
        )
        self.now_ms = _NOW_MS
        self.written: list[str] = []
        self.read: list[tuple[str, dict[str, Any]]] = []
        self.marks: list[tuple[str, str, str]] = []
        self.windows: list[tuple[Any, str, str]] = []
        self.records: list[tuple[str, str, list[int], list[str]]] = []
        self.noted: list[tuple[str, str, str]] = []
        self.cursor = ""

    async def hold(self, *statements: str) -> None:
        for statement in statements:
            await self.ch.execute(statement)

    async def clock_ms(self) -> int:
        return self.now_ms

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.now_ms / 1000, UTC).replace(tzinfo=None)

    async def run_pass(self, *, later_ms: int = 0) -> dict[str, Any]:
        """One pass `later_ms` after the last, from the cursor that one left, as the
        supervisor hands it on: a pass that leaves none keeps the one before it."""
        self.now_ms += later_ms
        self.written.clear()
        self.read.clear()
        ctx = pass_context.begin(anonymized_history.WORKER, resume_cursor=self.cursor)
        try:
            outcome: dict[str, Any] = await anonymized_history.run_pass()
        finally:
            pass_context.clear()
            self.cursor = ctx.cursor or self.cursor
            self.noted = list(ctx.failures)
        return outcome

    async def next_lap(self) -> dict[str, Any]:
        """The pass that starts the next lap: an hour after the last pass."""
        return await self.run_pass(later_ms=_HOUR_MS)

    async def versions(self, key: str, namespace: str = "n") -> list[tuple[Any, ...]]:
        """(version, value, reason, stamp second, content hash) of each version of `key`."""
        rows = await self.ch.query_all(
            "SELECT version, value, redaction_reason AS reason, toUnixTimestamp(redacted_at) "
            "AS at, toStringCutToZero(content_sha256) AS sha FROM loom.memory_versions "
            "WHERE namespace = {ns:String} AND memory_key = {k:String} ORDER BY version",
            {"ns": namespace, "k": key},
        )
        return [(r["version"], r["value"], r["reason"], r["at"], r["sha"]) for r in rows]

    async def rows(self, table: str, where: str = "1") -> list[dict[str, Any]]:
        """Every row of `table` that meets `where`, whole."""
        return await self.ch.query_all(
            f"SELECT * FROM loom.{table} WHERE {where} ORDER BY namespace, memory_key, version"
        )

    async def held(self, table: str, columns: str) -> list[tuple[Any, ...]]:
        """`columns` of each row of `table`, sorted."""
        rows = await self.ch.query_all(f"SELECT {columns} FROM loom.{table} ORDER BY {columns}")
        return [tuple(r.values()) for r in rows]

    async def operands(self) -> list[tuple[Any, ...]]:
        return await self.held("derived_facts", "memory_key, object")


@pytest.fixture
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None]
) -> _Store:
    """A `_Store` the scrub reads and writes, each of its writes handed to the governance
    guard first: a delete outside its journal path raises. The process has reached no
    key of a lap, no pre-copy of an authority migration is marked, and the typed record
    purge, the write marks and the purge windows are recorded in place of their stores."""
    held = _Store(tmp_path)
    ch = held.ch
    send, read_all = ch.execute, ch.query_all

    async def execute(sql: str, params: Any = None, **kw: Any) -> int:
        held.written.append(sql)
        return await send(sql, params, **kw)

    # Every read: `KeptCH.query_one` reads through `query_all`.
    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        held.read.append((sql, dict(params or {})))
        return await read_all(sql, params, **kw)

    async def bump(org: str, namespace: str, plane: str, **_: Any) -> None:
        held.marks.append((org, namespace, plane))

    async def within(spec: Any, org: str, namespace: str, **_: Any) -> None:
        held.windows.append((spec, org, namespace))

    async def purge_kind_records(
        org: str, target: Any, versions: list[int], heads: dict[str, Any]
    ) -> int:
        held.records.append((target.memory_key, target.memory_id, versions, sorted(heads)))
        return 0

    async def unmarked() -> None:
        return None

    monkeypatch.setattr(ch, "execute", execute)
    monkeypatch.setattr(ch, "query_all", query_all)
    census_guard(ch)
    for module in (reads, redaction, change_requests):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(key_walk, "clock_ms", held.clock_ms)
    monkeypatch.setattr(anonymize_scrub, "naive_utc_now", held.now)
    monkeypatch.setattr(anonymized_history._place, "reached", None)
    monkeypatch.setattr(authority_copy, "marker", unmarked)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    monkeypatch.setattr(index_state, "request_purge_within", within)
    monkeypatch.setattr(curation, "purge_kind_records", purge_kind_records)
    return held


@clickhouse
async def test_a_lap_redacts_each_version_below_a_shell_and_a_second_lap_sends_nothing(
    store: _Store,
) -> None:
    """`spend` holds two texts and the shell an expiry wrote over them. Before the lap
    both values are stored. The lap rewrites both versions as a redaction does, stamps
    them with its time and the history reason, bare, and keeps their hashes; the shell,
    in the history and as the head, is the row it was. The stamp is one mutation a
    table, `loom.memory_versions` last. The next lap reads the key again and sends no
    statement, and the one after it does not read the key. Fails when a version below
    the shell keeps its text, or when a lap writes twice."""
    await store.hold(*_expired("n", "spend", _OLDER, _OLD))
    stored = await store.versions("spend")
    assert [value for _v, value, *_ in stored[:2]] == [json.dumps(_OLDER), json.dumps(_OLD)]
    shell = await store.rows("memory_versions", "version = 3")
    head = await store.rows("memory")

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 2, "locked_skipped": 0}

    at = _NOW_MS // 1000
    assert await store.versions("spend") == [
        (1, REDACTED_VALUE, ANONYMIZED_HISTORY_REASON, at, sha256_value(_OLDER)),
        (2, REDACTED_VALUE, ANONYMIZED_HISTORY_REASON, at, sha256_value(_OLD)),
        (3, json.dumps(ANONYMIZED_VALUE), ANONYMIZED_REASON, _T, ANONYMIZED_SHA),
    ]
    assert await store.rows("memory_versions", "version = 3") == shell
    assert await store.rows("memory") == head
    assert _sent(store.written) == ["ALTER TABLE loom.memory_versions UPDATE"]
    assert store.marks == [("o", "n", "memory")]
    assert ANONYMIZED_HISTORY_REASON == "expired:history"

    assert await store.next_lap() == _PAID
    assert store.written == []
    assert await store.next_lap() == _NONE
    assert store.written == []
    assert len(await store.versions("spend")) == 3


@clickhouse
async def test_a_lap_deletes_the_rows_derived_from_the_text_below_a_shell(store: _Store) -> None:
    """`spend`, anonymized, holds an operand stated beside its text and one stored with
    no hash, the chunks of its text, a change request and a cached code answer; `gear`,
    which no expiry touched, holds the same, and another answer quotes a `spend` of the
    namespace `m`. Before the lap every row is stored. After it `spend` holds none of
    them, `gear` holds all of its own and the answer from `m` stays; the chunk index is
    asked for a rebuild inside the namespace's purge window, the namespace takes a write
    mark, and the typed record purge is called with every version at or below the
    shell. Fails when a row derived from the anonymized text is still stored, or an
    answer that quotes another namespace's memory at the same key is deleted."""
    await store.hold(
        *_expired("n", "spend", _LONG),
        *_held(_version("n", "gear", 1, _OTHER_LONG)),
        *await _operands("n", "spend", ("helmet", _LONG), ("tyre pump", None)),
        *await _operands("n", "gear", ("tent", _OTHER_LONG), ("stove", None)),
        *_chunks_of("n", "spend", _LONG),
        *_chunks_of("n", "gear", _OTHER_LONG),
        *(_answer(key) for key in ("spend", "gear")),
        _answer("spend", "m"),
        *(_request("n", key) for key in ("spend", "gear")),
    )
    gear_chunks = len(_chunks_of("n", "gear", _OTHER_LONG))
    assert len(await store.operands()) == 4
    assert len(await store.held("memory_chunks", "parent_memory_key, chunk_index")) > gear_chunks
    answers = "memory_namespace, memory_keys"
    assert len(await store.held("code_answers", answers)) == 3
    assert await store.held("memory_change_requests", "memory_key") == [("gear",), ("spend",)]

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}

    assert await store.operands() == [("gear", "stove"), ("gear", "tent")]
    chunks = await store.held("memory_chunks", "parent_memory_key, chunk_index")
    assert chunks == [("gear", index) for index in range(gear_chunks)]
    assert await store.held("code_answers", answers) == [("m", ["spend"]), ("n", ["gear"])]
    assert await store.held("memory_change_requests", "memory_key") == [("gear",)]
    assert store.windows == [(MEMORY_CHUNK_INDEX, "o", "n")]
    assert store.marks == [("o", "n", "memory"), ("o", "n", "memory")]
    assert store.records == [("spend", _MID, [1, 2], [])]
    # The deletes come before the stamp, which marks the scrub as made.
    tables = _sent(store.written)
    assert tables[-1] == "ALTER TABLE loom.memory_versions UPDATE"
    assert [t for t in tables if t.startswith("DELETE")] == [
        "DELETE FROM loom.derived_facts",
        "DELETE FROM loom.memory_change_requests",
        "DELETE FROM loom.memory_chunks",
        "DELETE FROM loom.code_answers",
    ]


@clickhouse
async def test_a_key_written_again_keeps_what_its_head_holds(store: _Store) -> None:
    """`spend` held a short text and then a long one, was anonymized, and was written
    again with the same long text; another session of the same agent and user holds a
    live row at the key with another long text; a captured turn's chunk lists the key as
    its parent. Change requests were asked on the text below the shell, under both names
    of the key, and one of them decided before the expiry; others were asked on the
    shell and on the text written again, and that one decided. After the lap both
    versions below the shell are redacted and the head above it is as it was; the
    operand stated beside the head's text and the chunks of both live rows stay, the
    captured turn's chunk stays, and the operand stated beside the short text and the
    chunk only an anonymized text wrote are gone. The requests asked below the shell
    are gone with the decision recorded before it; the request on the shell, the one on
    the text written again and its decision stay. Fails when the scrub deletes a row a
    live head still holds, another session's, or a request on what the key holds now."""
    other = ("a", "-", "s2")
    stale = sha256_value("a passage only the anonymized text held")
    raw = sha256_value("a passage of a captured turn")
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD),
            _version("n", "spend", 2, _LONG, timer=True),
            _version("n", "spend", 3, None),
            _version("n", "spend", 4, _LONG),
        ),
        *_held(_version("n", "spend", 9, _OTHER_LONG, who=other)),
        *await _operands("n", "spend", ("helmet", _LONG), ("tyre pump", _OLD)),
        *_chunks_of("n", "spend", _LONG),
        *_chunks_of("n", "spend", _OTHER_LONG),
        _chunk("n", "spend", 900, stale),
        _chunk("n", "spend", 0, raw, session="s-captured"),
        _request("n", "spend", on=2, at=2, mark="below"),
        _request("n", "spend", at=2, decided=True, mark="below"),
        _request("n~derived", "spend", on=1, mark="below, under the other name"),
        _request("n", "spend", on=3, at=3, mark="on the shell"),
        _request("n", "spend", on=4, at=5, mark="above"),
        _request("n", "spend", at=6, decided=True, mark="above"),
    )
    head = await store.rows("memory")
    kept = await store.held("memory_chunks", "session_id, chunk_index, content_sha256")
    asked = "namespace, requester, base_version, version"
    assert len(await store.held("memory_change_requests", asked)) == 6

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 2, "locked_skipped": 0}

    values = [value for _v, value, *_ in await store.versions("spend")]
    assert values == [
        REDACTED_VALUE,
        REDACTED_VALUE,
        json.dumps(ANONYMIZED_VALUE),
        json.dumps(_LONG),
        json.dumps(_OTHER_LONG),
    ]
    assert await store.rows("memory") == head
    assert await store.operands() == [("spend", "helmet")]
    left = await store.held("memory_chunks", "session_id, chunk_index, content_sha256")
    assert left == [row for row in kept if row[2] != stale]
    assert ("s-captured", 0, raw) in left
    assert await store.held("memory_change_requests", asked) == [
        ("n", "", 0, 6),
        ("n", "agent:b", 3, 3),
        ("n", "agent:b", 4, 5),
    ]


def test_a_version_read_twice_is_owed_while_one_copy_of_it_is() -> None:
    """Two parts hold version 1 of a key below its shell, one copy stamped and one with
    its text, and two hold the shell, one copy with a column a redaction clears. In
    either order of the copies the version is below the pin once and owed, and the
    shell is held. With every copy stamped and none holding a column, nothing is owed.
    Fails when the copy read first decides for the version."""

    def copy(version: int, *, stamped: int, held: int = 0) -> dict[str, Any]:
        return {
            "namespace": "n",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "spend",
            "version": version,
            "memory_id": _MID,
            "sha": ANONYMIZED_SHA if version == 2 else sha256_value(_OLD),
            "stamped": stamped,
            "memory_type": "semantic",
            "tags": [],
            "pin": 2,
            "pin_namespace": "n",
            "held": held,
            "changed": 0,
        }

    texts = [copy(1, stamped=1), copy(1, stamped=0)]
    shells = [copy(2, stamped=1), copy(2, stamped=1, held=1)]
    for below in (texts, texts[::-1]):
        for top in (shells, shells[::-1]):
            [pin] = redaction._pins([*below, *top], None)
            assert [(b.version, b.stamped) for b in pin.below] == [(1, False)]
            assert (pin.version, pin.held) == (2, (("n", 2),))
            assert (pin.owed(), pin.cut) == ([("n", 1), ("n", 2)], False)

    [pin] = redaction._pins([texts[0], texts[0], shells[0], shells[0]], None)
    assert (pin.below[0].stamped, pin.held, pin.owed()) == (True, (), [])


@clickhouse
async def test_a_lap_purges_the_typed_record_of_an_anonymized_decision(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision whose row an expiry anonymized: its record is stored, in the record
    table and in the version mirror, and a read of the key's records returns it. After
    the lap the record tables hold no row of it, the read returns none, the version
    that stated it is redacted, and the namespace's record reads take a write mark.
    Fails when the lap leaves the record."""
    writer = ("agent-1", "u1", "-")
    stated = memory_value(_fields("old"))
    store.ch.create(*(ddl(table) for table in _RECORD_TABLES), view("memory_record_versions_mv"))
    await store.hold(
        *_held(
            _version(
                "team",
                _KEY,
                10,
                stated,
                timer=True,
                who=writer,
                org="acme",
                memory_type="'decision'",
            ),
            _version("team", _KEY, 20, None, who=writer, org="acme", memory_type="'decision'"),
        )
    )
    record = {"record_id": _RECORD, "record_json": json.dumps(_fields("old")), "status": "active"}
    await store.ch.insert("loom.memory_records", [_WRITTEN | record | {"version": 11}])
    monkeypatch.setattr(curation, "purge_kind_records", _PURGE_KIND_RECORDS)
    identity = ("acme", "team", *writer, _KEY)
    assert [r.record_id for r in await redaction.kind_records(identity, ["decision"])] == [_RECORD]

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}

    assert await redaction.kind_records(identity, ["decision"]) == []
    for table in ("memory_records", "memory_record_versions"):
        assert await store.ch.query_all(f"SELECT record_id FROM loom.{table}") == []
    assert (await store.versions(_KEY, "team"))[0][1:3] == (
        REDACTED_VALUE,
        ANONYMIZED_HISTORY_REASON,
    )
    assert ("acme", "team", "record") in store.marks


@clickhouse
async def test_a_copy_of_a_shell_above_later_text_widens_nothing(store: _Store) -> None:
    """`spend` was anonymized, written again, and then holds a copy of the shell above
    that text, as a rollback to the shell leaves it. The lap redacts the version below
    the first shell alone: the later text keeps its value and so do both shells. Fails
    when a copy of a shell is read as a version an expiry wrote."""
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD, timer=True),
            _version("n", "spend", 2, None),
            _version("n", "spend", 3, _LIVE),
            _version("n", "spend", 4, None),
        )
    )

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}

    stored = await store.versions("spend")
    assert [(v, value, reason) for v, value, reason, *_ in stored] == [
        (1, REDACTED_VALUE, ANONYMIZED_HISTORY_REASON),
        (2, json.dumps(ANONYMIZED_VALUE), ANONYMIZED_REASON),
        (3, json.dumps(_LIVE), ""),
        (4, json.dumps(ANONYMIZED_VALUE), ANONYMIZED_REASON),
    ]


@clickhouse
async def test_the_pin_is_told_by_the_timer_below_it_not_by_its_reason(store: _Store) -> None:
    """`spend` holds a shell whose reason a redaction replaced, above the version whose
    `anonymize` timer ran out: the version below it is redacted. `untimed` holds a row
    with the shell's hash, a stamp and the expiry's reason above a version that carried
    no timer, and `early` one above a version whose timer had not run out at the stamp:
    both keep their text, and the lap pays neither. Fails when the pin is read from the
    reason, or without the timer."""
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD, timer=True),
            _version("n", "spend", 2, None, stamp="pii|admin"),
        ),
        *_held(_version("n", "untimed", 1, _OLD), _version("n", "untimed", 2, None)),
        *_held(
            _version("n", "early", 1, _OLD, timer=True),
            _version("n", "early", 2, None, at=_T - 120),
        ),
    )

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}

    assert (await store.versions("spend"))[0][1:3] == (REDACTED_VALUE, ANONYMIZED_HISTORY_REASON)
    assert (await store.versions("spend"))[1][2] == "pii|admin"
    for key in ("untimed", "early"):
        assert (await store.versions(key))[0][1:3] == (json.dumps(_OLD), "")


@clickhouse
@pytest.mark.parametrize("mode", ["no_delete", "read_only"])
async def test_a_lock_holds_a_scrub_not_made_and_not_the_repeat_of_one_made(
    store: _Store, mode: str
) -> None:
    """`held` has a version to stamp and a head locked against `delete`: the lap leaves
    its text and its operand and counts it. `made` is locked the same way and its
    version below the shell is already stamped: the lap deletes the operand a restore
    brought back. Once `held` is unlocked, the next full lap redacts it. Fails when a
    lock is passed, or holds the deletes of a scrub already made."""
    locked = {"lock_mode": f"'{mode}'"}
    await store.hold(
        *_held(
            _version("n", "held", 1, _OLD, timer=True), _version("n", "held", 2, None, **locked)
        ),
        *_held(
            _version("n", "made", 1, _OLD, timer=True, stamp=ANONYMIZED_HISTORY_REASON),
            _version("n", "made", 2, None, **locked),
        ),
        *await _operands("n", "held", ("helmet", _OLD)),
        *await _operands("n", "made", ("tyre pump", _OLD)),
    )

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 0, "locked_skipped": 1}

    assert await store.operands() == [("held", "helmet")]
    assert (await store.versions("held"))[0][1] == json.dumps(_OLD)
    assert _sent(store.written) == ["DELETE FROM loom.derived_facts"]

    # The unlock writes a copy of the shell above it, with no lock. No row of the key is
    # stamped since the first lap began, so a full lap finds it.
    await store.hold(*_held(_version("n", "held", 3, None)))
    outcome = await store.run_pass(later_ms=24 * _HOUR_MS)
    assert outcome == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("held"))[0][1:3] == (REDACTED_VALUE, ANONYMIZED_HISTORY_REASON)
    assert await store.operands() == []


@clickhouse
async def test_no_pass_stamps_inside_the_rest_a_stamp_left(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stamp that took two seconds leaves a rest of nine times that, counted from the
    end of its pass on the store's clock. A pass inside the rest reads nothing, sends
    nothing and answers `resting`, with a newly anonymized key in the store; the first
    pass past the rest's end stamps it. Fails when a stamp follows another without the
    rest."""
    ticks = iter(range(0, 10_000, 2))
    clock = SimpleNamespace(monotonic=lambda: float(next(ticks)))
    monkeypatch.setattr(anonymize_scrub, "time", clock)
    monkeypatch.setattr(anonymized_history, "time", clock)
    await store.hold(*_expired("n", "spend", _OLD))

    assert (await store.run_pass())["versions_stamped"] == 1
    # The pass began at tick 0, stamped between ticks 2 and 4, and ended at tick 6.
    left = Cursor.parse(store.cursor)
    assert left is not None and left.passed
    assert left.rest == _NOW_MS + 6_000 + 9 * 2_000
    assert anonymized_history._REST_TIMES == 9

    await store.hold(*_expired("n", "gear", _OLD, at=_T + 700))
    assert await store.run_pass(later_ms=23_999) == {"resting": 1}
    assert (store.read, store.written) == ([], [])
    assert (await store.versions("gear"))[0][1] == json.dumps(_OLD)
    assert Cursor.parse(store.cursor) == left

    assert (await store.next_lap())["versions_stamped"] == 1
    assert (await store.versions("gear"))[0][1] == REDACTED_VALUE


@clickhouse
@pytest.mark.parametrize(
    "column", [*(c for c in SCRUBBED if c not in ("value", "value_json")), "tags"]
)
async def test_a_shell_that_holds_a_column_a_redaction_clears_is_cleared(
    store: _Store, column: str
) -> None:
    """A shell written with a column a redaction clears (each of `SCRUBBED` beside the
    value, and a set-aside note among its tags), above a version the scrub stamped
    before: the lap rewrites the shell as a redaction does, in the history and as the
    head, and it keeps its reason, its time and its hash; the version below it is the
    row it was. A second lap sends nothing. Fails when the shell keeps the column, or
    loses its marker."""
    note = f"{SET_ASIDE_NOTE}kept for the audit"
    holding = (
        f"['team', '{note}']"
        if column == "tags"
        else "'seen in a call'"
        if isinstance(SCRUBBED[column], str)
        else "['Trek']"
    )
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD, timer=True, stamp=ANONYMIZED_HISTORY_REASON, at=_T + 9),
            _version("n", "spend", 2, None, stamp=f"{ANONYMIZED_REASON}|gdpr", **{column: holding}),
        )
    )
    below = await store.rows("memory_versions", "version = 1")

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}

    for table in ("memory_versions", "memory"):
        [shell] = await store.rows(table, "version = 2")
        assert shell[column] == (["team"] if column == "tags" else SCRUBBED[column])
        assert {name: shell[name] for name in SCRUBBED if name != "value_json"} == {
            name: cleared for name, cleared in SCRUBBED.items() if name != "value_json"
        }
        assert shell["redaction_reason"] == f"{ANONYMIZED_REASON}|gdpr"
        assert int(shell["redacted_at"].replace(tzinfo=UTC).timestamp()) == _T
        assert shell["content_sha256"] == ANONYMIZED_SHA
    assert await store.rows("memory_versions", "version = 1") == below
    assert _sent(store.written) == [
        "ALTER TABLE loom.memory UPDATE",
        "ALTER TABLE loom.memory_versions UPDATE",
    ]
    # The shell kept its time, so no row of the key is stamped since: a full lap reads it.
    assert await store.run_pass(later_ms=24 * _HOUR_MS) == _NONE
    assert store.written == []


@clickhouse
async def test_a_cursor_from_before_a_stamp_repeats_the_deletes(store: _Store) -> None:
    """A lap that finds no key leaves its cursor; the key is anonymized after it and the
    next lap pays it. Two laps later the key is no candidate: an operand stored at it
    again, as a restore of the derived tables brings one back under a stamped version,
    stays. With the first cursor back in the status row, as the same restore leaves it,
    the next lap reads the stamps from that lap's start and deletes the operand, and
    stamps nothing. Fails when a restored status row leaves restored rows stored."""
    assert await store.run_pass() == _NONE
    before = store.cursor
    await store.hold(*_expired("n", "spend", _OLD, at=_T + 700))
    assert (await store.next_lap())["versions_stamped"] == 1
    assert await store.next_lap() == _PAID
    await store.hold(*await _operands("n", "spend", ("helmet", _OLD)))
    assert await store.next_lap() == _NONE
    assert await store.operands() == [("spend", "helmet")]

    store.cursor = before
    anonymized_history._place.reached = None
    assert await store.next_lap() == _PAID
    assert await store.operands() == []
    assert _sent(store.written) == ["DELETE FROM loom.derived_facts"]


@clickhouse
async def test_the_cursor_names_the_agent_the_lap_reached_and_no_key(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two keys a page and room for one page in a pass, a pass over three
    anonymized keys of one agent pays two, stamps them and leaves a cursor that names
    the org, the namespace and the agent, and no user, session or key. The same process
    goes on from the key it reached and pays the third; a process that starts from the
    stored cursor reads the agent's keys again, pays all three and stamps nothing.
    Fails when the status row names a person or a memory key."""
    who = ("agent-7", "user-31", "session-55")
    for key in ("k1", "k2", "k3"):
        await store.hold(*_expired("n", key, _OLD, who=who))
    monkeypatch.setattr(redaction, "OPERAND_PAGE", 2)
    room = [anonymize_scrub.PAGE_ROOM_S + 1]
    monkeypatch.setattr(pass_context, "time_left", lambda: room.pop(0) if room else 0.0)

    assert await store.run_pass() == {"keys_paid": 2, "versions_stamped": 2, "locked_skipped": 0}

    stored = json.loads(store.cursor)
    assert stored["after"] == ["o", "n", "agent-7"] and stored["passed"] is False
    assert not any(part in store.cursor for part in ("user-31", "session-55", "k1", "k2"))
    assert set(stored) == {"since", "after", "passed", "floor", "full", "daily", "rest", "behind"}
    reached = anonymized_history._place.reached
    assert reached is not None and reached.after == ("o", "n", *who, "k2")

    second = store.cursor
    room[:] = [anonymize_scrub.PAGE_ROOM_S + 1] * 3
    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}

    store.cursor = second
    anonymized_history._place.reached = None
    room[:] = [anonymize_scrub.PAGE_ROOM_S + 1] * 3
    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 3, "versions_stamped": 0, "locked_skipped": 0}
    assert store.written == []
    assert anonymize_scrub.PAGE_ROOM_S == 120.0 and anonymize_scrub.PAGE_READ_S == 60.0


@clickhouse
async def test_the_reads_no_key_bounds_have_the_deadline_of_a_pages_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of the next namespace that holds a candidate key and the read of a
    namespace's candidate keys, which no key bounds, each run under the page read's
    deadline in place of a read's own; the read of the page's versions, by key, runs
    under a read's own. No deadline outlasts the pass. Fails when a read over every row
    past a bound is left to a read's deadline."""
    seen: dict[str, float] = {}

    def recorded(read: str) -> Callable[..., Any]:
        answer = getattr(redaction, read)

        async def call(*args: Any, **how: Any) -> Any:
            seen[read] = statement_timeout_var.get()
            return await answer(*args, **how)

        return call

    for read in ("anonymized_namespace", "anonymized_candidates", "history_of_keys"):
        monkeypatch.setattr(redaction, read, recorded(read))
    await store.hold(*_expired("n", "spend", _OLD))

    assert (await store.run_pass())["versions_stamped"] == 1

    assert seen == {
        "anonymized_namespace": anonymize_scrub.PAGE_READ_S,
        "anonymized_candidates": anonymize_scrub.PAGE_READ_S,
        "history_of_keys": 0.0,
    }
    assert statement_timeout_var.get() == 0.0


def _one_version_a_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make one statement of a stamp carry one version of a key named as `k1` is, and a
    page one key."""
    row = ("o", "n", *_WRITER, "k1", 1)
    monkeypatch.setattr(ch_params, "URL_PARAM_BYTES", ch_params.url_width(row) + 2)
    monkeypatch.setattr(redaction, "OPERAND_PAGE", 1)
    assert redaction.one_stamp([row, row]) == [row]


@clickhouse
async def test_a_page_past_one_that_left_a_version_waits_for_room_for_the_stamp(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one key a page and two anonymized keys, a pass that has room for a page and
    not for a stamp beside it reads the first page, which leaves a version, stamps it
    and reads no second page: the second key keeps its text. A pass with less room and
    no version left behind it reads both pages. Fails when a pass starts a page that
    leaves the stamp of the versions it holds no room."""
    for key in ("k1", "k2"):
        await store.hold(*_expired("n", key, _OLD))
    monkeypatch.setattr(redaction, "OPERAND_PAGE", 1)
    beside_a_stamp = anonymize_scrub.PAGE_ROOM_S + anonymize_scrub.STAMP_ROOM_S
    room = [beside_a_stamp] * 2
    monkeypatch.setattr(pass_context, "time_left", lambda: room.pop(0) if room else 0.0)

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert room == []
    assert (await store.versions("k2"))[0][1] == json.dumps(_OLD)

    # From the first key again, as a process that starts with no cursor: the first page
    # leaves nothing to stamp, so the second starts with a page's room alone.
    store.cursor = ""
    anonymized_history._place.reached = None
    room[:] = [anonymize_scrub.PAGE_ROOM_S + 1] * 2
    outcome = await store.run_pass(later_ms=_HOUR_MS)
    assert outcome == {"keys_paid": 2, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("k2"))[0][1] == REDACTED_VALUE
    assert anonymize_scrub.STAMP_ROOM_S == 300.0


@clickhouse
async def test_a_key_with_nothing_left_to_stamp_leaves_a_pre_copy_again(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-copy of an authority migration is marked, and the read of its marker fails
    once. The pass that stamps the key ends with that failure after the stamp: the
    version is redacted, the namespace has its write mark, and the pre-copy still holds
    the namespace. The next pass reads the key with nothing left to stamp and takes the
    namespace out of the pre-copy. Fails when a pass that stopped between the stamp and
    the pre-copy leaves the copy the text, or when the write mark waits on the copy."""
    failures = [RuntimeError("the marker's read did not answer")]
    forgotten: list[tuple[str, str, list[str]]] = []

    async def marker() -> str:
        if failures:
            raise failures.pop()
        return "the copy"

    async def forget(copy: str, org: str, namespaces: list[str]) -> int:
        forgotten.append((copy, org, list(namespaces)))
        return 0

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget", forget)
    await store.hold(*_expired("n", "spend", _OLD))

    with pytest.raises(RuntimeError, match="did not answer"):
        await store.run_pass()
    assert (await store.versions("spend"))[0][1] == REDACTED_VALUE
    assert store.marks == [("o", "n", "memory")] and forgotten == []

    assert await store.run_pass(later_ms=_HOUR_MS) == _PAID
    assert forgotten == [("the copy", "o", ["n"])]
    assert store.written == []


@clickhouse
async def test_keys_one_parameter_cannot_carry_together_are_bound_in_runs(store: _Store) -> None:
    """Four anonymized keys too long for one bound parameter to carry together, each
    with an operand, a `memory.set` chunk, a change request and a cached code answer.
    Every list the lap binds fits one parameter, the keys lose the rows derived from
    their text and their versions are redacted. Fails when a lap binds the keys of a
    page in one list whatever their length."""
    keys = [f"{name}-{'k' * 20_000}" for name in ("bike", "gear", "spend", "tent")]
    for key in keys:
        await store.hold(
            *_expired("n", key, _OLD),
            *await _operands("n", key, ("helmet", _OLD)),
            _chunk("n", key, 0, sha256_value("a passage only the anonymized text held")),
            _answer(key),
            _request("n", key),
        )
    assert not ch_params.fits([(*_WRITER, key) for key in keys])
    derived = ("derived_facts", "memory_chunks", "code_answers", "memory_change_requests")
    for table in derived:
        assert len(await store.held(table, "org")) == len(keys)

    assert await store.run_pass() == {"keys_paid": 4, "versions_stamped": 4, "locked_skipped": 0}

    lists = [
        (" ".join(sql.split())[:60], name, held)
        for sql, params in store.read
        for name, held in params.items()
        if isinstance(held, list)
    ]
    assert lists
    assert [(sql, name) for sql, name, held in lists if not ch_params.fits(held)] == []
    for table in derived:
        assert await store.held(table, "org") == []
    assert [(await store.versions(key))[0][1] for key in keys] == [REDACTED_VALUE] * 4


@clickhouse
async def test_two_passes_from_one_cursor_count_nothing_twice(store: _Store) -> None:
    """Two copies of the worker start from the same stored cursor. The first pays the
    key: it deletes the operand and stamps the version. The second reads the same page,
    finds the deletes made and nothing to stamp, and sends no statement. Fails when a
    pass deletes or stamps without counting first."""
    await store.hold(
        *_expired("n", "spend", _OLD), *await _operands("n", "spend", ("helmet", _OLD))
    )

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    stamped = await store.versions("spend")

    store.cursor = ""
    anonymized_history._place.reached = None
    assert await store.run_pass(later_ms=60_000) == _PAID
    assert store.written == []
    assert await store.versions("spend") == stamped


@clickhouse
@pytest.mark.parametrize(
    "read", ["anonymized_namespace", "anonymized_candidates", "history_of_keys"]
)
async def test_a_read_the_store_could_not_answer_is_sent_once_more_in_the_pass(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """A read of the lap fails because the store does not answer. Twice in a row, the
    pass ends with the failure after two attempts: it is the store's, so no namespace is
    left behind, and the version keeps its text. When the second attempt answers, the
    pass goes on and redacts the version."""
    answer = getattr(redaction, read)
    failures: list[Exception] = []
    attempts = 0

    async def failing(*args: Any, **how: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if failures:
            raise failures.pop(0)
        return await answer(*args, **how)

    monkeypatch.setattr(redaction, read, failing)
    await store.hold(*_expired("n", "spend", _OLD))

    failures[:] = [ConnectionResetError("reset"), ConnectionResetError("reset again")]
    with pytest.raises(ConnectionResetError, match="again"):
        await store.run_pass()
    assert attempts == 2 and store.written == [] and store.noted == []
    assert (await store.versions("spend"))[0][1] == json.dumps(_OLD)

    failures[:] = [ConnectionResetError("reset")]
    assert (await store.run_pass())["versions_stamped"] == 1
    assert (await store.versions("spend"))[0][1] == REDACTED_VALUE


@clickhouse
async def test_a_read_of_the_next_namespace_that_fails_ends_the_pass(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of the next namespace that holds a candidate key fails with an error no
    retry passes. No namespace is the failure's own: the pass ends with it after one
    attempt, notes no page, and the version keeps its text."""
    attempts = 0

    async def failing(*_args: Any, **_how: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise ValueError("a statement the store refuses")

    monkeypatch.setattr(redaction, "anonymized_namespace", failing)
    await store.hold(*_expired("n", "spend", _OLD))

    with pytest.raises(ValueError, match="refuses"):
        await store.run_pass()
    assert attempts == 1 and store.noted == []
    assert (await store.versions("spend"))[0][1] == json.dumps(_OLD)


@clickhouse
async def test_a_namespace_whose_keys_cannot_be_read_is_left_and_holds_no_other(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two namespaces hold an anonymized key each, and the read of the first one's
    candidate keys fails with an error no retry passes. The pass goes on: it notes the
    failure, counts the namespace as left, redacts the key of the second and ends the
    lap. With the read answering again, the next full lap redacts the key that was left.
    Fails when one namespace's failure ends the pass, or when the keys it left are not
    taken again."""
    answer = redaction.anonymized_candidates
    refused = ["m"]
    attempts = 0

    async def failing(org: str, namespace: str, *args: Any, **how: Any) -> Any:
        nonlocal attempts
        if namespace in refused:
            attempts += 1
            raise ValueError("a statement the store refuses")
        return await answer(org, namespace, *args, **how)

    monkeypatch.setattr(redaction, "anonymized_candidates", failing)
    await store.hold(*_expired("m", "spend", _OLD), *_expired("n", "spend", _OLD))

    assert await store.run_pass() == {
        "keys_paid": 1,
        "versions_stamped": 1,
        "locked_skipped": 0,
        "namespaces_left": 1,
    }
    assert attempts == 1 and [what for what, _class, _text in store.noted] == ["page"]
    assert (await store.versions("spend", "m"))[0][1] == json.dumps(_OLD)
    assert (await store.versions("spend", "n"))[0][1] == REDACTED_VALUE
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed

    refused.clear()
    outcome = await store.run_pass(later_ms=24 * _HOUR_MS)
    assert outcome == {"keys_paid": 2, "versions_stamped": 1, "locked_skipped": 0}
    assert store.noted == []
    assert (await store.versions("spend", "m"))[0][1:3] == (
        REDACTED_VALUE,
        ANONYMIZED_HISTORY_REASON,
    )


@clickhouse
async def test_a_full_lap_finds_a_key_whose_stamps_are_old(store: _Store) -> None:
    """A version stored below a shell after the laps that paid it, as an import brings
    one: no row of the key is stamped after the hourly laps' floors, so they pass it by,
    and the first lap a day after the last full one redacts it."""
    await store.hold(*_expired("n", "spend", _OLD))
    assert (await store.run_pass())["versions_stamped"] == 1
    assert await store.next_lap() == _PAID
    await store.hold(_version("n", "spend", 1, _OLDER).replace("', 1, NULL", "', 0, NULL"))
    assert [v for v, *_ in await store.versions("spend")] == [0, 1, 2]

    assert await store.next_lap() == _NONE
    full = Cursor.parse(store.cursor)
    assert full is not None and not full.full

    outcome = await store.run_pass(later_ms=24 * _HOUR_MS)
    assert outcome == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("spend"))[0][1:3] == (REDACTED_VALUE, ANONYMIZED_HISTORY_REASON)
    full = Cursor.parse(store.cursor)
    assert full is not None and full.full and full.daily == store.now_ms
    assert (anonymized_history._LAP_S, anonymized_history._FULL_LAP_S) == (3600, 86400)


@clickhouse
async def test_the_operand_sweep_reads_no_version_the_scrub_stamped(store: _Store) -> None:
    """The redacted operand sweep takes a key that holds an operand stored with no hash
    and a version a redaction stamped. A version the scrub stamped with the history
    reason is no such version: the page leaves the key out."""
    await store.hold(
        _version("n", "spend", 1, _OLD, stamp=ANONYMIZED_HISTORY_REASON),
        _version("n", "gear", 1, _OLD, stamp="pii|admin"),
        *await _operands("n", "spend", ("tyre pump", None)),
        *await _operands("n", "gear", ("tent", None)),
    )

    page = await redaction.redacted_operand_keys("o", "n", ("", "", "", ""))

    assert [held.memory_key for held in page] == ["gear"]


@clickhouse
async def test_a_copy_over_a_shell_that_changed_a_cleared_column_is_left_as_written(
    store: _Store,
) -> None:
    """`spend` was anonymized and then rejected: the copy above the shell holds the
    shell's hash, time and reason beside the reviewer's reason. The lap redacts the
    version below the shell, leaves the copy the row it was, in the history and as the
    head, and counts it. Fails when the lap empties a reason written over the shell, or
    rewrites that row's value."""
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD, timer=True),
            _version("n", "spend", 2, None),
            _version(
                "n",
                "spend",
                3,
                None,
                status="'rejected'",
                rejection_reason="'not ours to keep'",
            ),
        )
    )
    copy = await store.rows("memory_versions", "version = 3")
    head = await store.rows("memory")
    assert copy[0]["rejection_reason"] == "not ours to keep"
    assert copy[0]["value"] == json.dumps(ANONYMIZED_VALUE)

    outcome = await store.run_pass()

    assert await store.rows("memory_versions", "version = 3") == copy
    assert await store.rows("memory") == head
    assert outcome == {
        "keys_paid": 1,
        "versions_stamped": 1,
        "locked_skipped": 0,
        "changed_copies_left": 1,
    }
    assert (await store.versions("spend"))[0][1:3] == (REDACTED_VALUE, ANONYMIZED_HISTORY_REASON)
    assert _sent(store.written) == ["ALTER TABLE loom.memory_versions UPDATE"]


@clickhouse
async def test_an_unchanged_copy_of_a_shell_that_holds_a_cleared_column_is_cleared(
    store: _Store,
) -> None:
    """A shell written with evidence and a set-aside note, and above it a copy that
    holds the same, as a touch leaves one: the lap clears both rows, in the history and
    the copy as the head too, and each keeps its reason, its time and its hash. Fails
    when a copy that changed nothing keeps a column its shell held."""
    held = {
        "evidence": "'seen in a call'",
        "tags": f"['team', '{SET_ASIDE_NOTE}kept for the audit']",
    }
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD, timer=True),
            _version("n", "spend", 2, None, **held),
            _version("n", "spend", 3, None, **held),
        )
    )

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 3, "locked_skipped": 0}

    rows = [*await store.rows("memory_versions", "version >= 2"), *await store.rows("memory")]
    assert [row["version"] for row in rows] == [2, 3, 3]
    for row in rows:
        assert (row["evidence"], row["tags"]) == ("", ["team"])
        assert row["redaction_reason"] == ANONYMIZED_REASON
        assert int(row["redacted_at"].replace(tzinfo=UTC).timestamp()) == _T
        assert row["content_sha256"] == ANONYMIZED_SHA


@clickhouse
async def test_an_unchanged_copy_of_a_shell_under_the_other_name_is_cleared(
    store: _Store,
) -> None:
    """A shell written with evidence under the namespace's own name, then moved to the
    derived shadow: the tombstone the move left under the first name and the live copy
    under the shadow both hold what the shell holds. The lap clears the three rows, each
    under the name that stores it, in the history and as the head of each name, and each
    keeps its reason and its time. Fails when a copy of a shell stored under the key's
    other name keeps a column its shell held."""
    shadow = "n~derived"
    held = {"evidence": "'seen in a call'"}
    moved = {"tombstoned_at": f"toDateTime({_T + 5})", "source_trace": f"'{SUPERSEDED_TRACE}'"}
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLD, timer=True),
            _version("n", "spend", 2, None, **held),
            _version("n", "spend", 3, None, **held, **moved),
        ),
        *_held(_version(shadow, "spend", 3, None, **held)),
    )

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 4, "locked_skipped": 0}

    rows = [*await store.rows("memory_versions", "version >= 2"), *await store.rows("memory")]
    assert sorted((row["namespace"], row["version"]) for row in rows) == [
        ("n", 2),
        ("n", 3),
        ("n", 3),
        (shadow, 3),
        (shadow, 3),
    ]
    for row in rows:
        assert row["evidence"] == ""
        assert row["redaction_reason"] == ANONYMIZED_REASON
        assert int(row["redacted_at"].replace(tzinfo=UTC).timestamp()) == _T


@clickhouse
@pytest.mark.parametrize("bound", ["statement", "read"])
async def test_a_shell_is_cleared_with_every_unchanged_copy_above_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """A shell written with evidence above a version the scrub stamped before, and above
    it two copies that hold the same, as a touch and a lock leave them. With one version
    a statement, and with two versions a read, a lap cannot clear the three rows at
    once: it clears a copy first, and the shell with the last copy or after it, over
    laps that follow one another. Every row ends cleared, in the history and as the
    head, and none is counted as changed. Fails when the shell is cleared before a copy
    above it, which then reads as a copy its writer changed."""
    held = {"evidence": "'seen in a call'"}
    await store.hold(
        *_held(
            _version("n", "k1", 1, _OLD, timer=True, stamp=ANONYMIZED_HISTORY_REASON, at=_T + 9),
            _version("n", "k1", 2, None, **held),
            _version("n", "k1", 3, None, **held),
            _version("n", "k1", 4, None, **held),
        )
    )
    if bound == "statement":
        _one_version_a_statement(monkeypatch)
    else:
        monkeypatch.setattr(redaction, "HISTORY_ROWS", 2)

    async def evidence() -> list[str]:
        rows = [*await store.rows("memory_versions", "version >= 2"), *await store.rows("memory")]
        return [row["evidence"] for row in rows]

    first = await store.run_pass()
    assert first == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert (await evidence())[0] == "seen in a call"
    outcomes = [first]
    for _pass in range(5):
        outcomes.append(await store.run_pass(later_ms=60_000))

    assert await evidence() == [""] * 4
    assert sum(outcome["versions_stamped"] for outcome in outcomes) == 3
    assert not any("changed_copies_left" in outcome for outcome in outcomes)
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed and not ended.behind


@clickhouse
async def test_a_full_lap_takes_a_shell_that_holds_a_cleared_column_a_lap_went_past(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one version a statement and one key a page, `k1` holds two texts below its
    shell and `k3`, after it, a version a redaction stamped before the expiry below a
    shell written with evidence. The first lap stamps a version of `k1` and stands past
    the namespace, so it never reads `k3`, which holds no row stamped since and no
    version without a stamp. The full laps that follow take it: the shell is cleared, in
    the history and as the head, and keeps its reason and its time. Fails when a key
    whose shell alone owes the scrub is taken by the first lap only."""
    await store.hold(
        *_expired("n", "k1", _OLDER, _OLD),
        *_held(
            _version("n", "k3", 1, _OLD, timer=True, stamp="pii|admin", at=_T - 30),
            _version("n", "k3", 2, None, evidence="'seen in a call'"),
        ),
    )
    _one_version_a_statement(monkeypatch)

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    past = json.loads(store.cursor)
    assert (past["after"], past["behind"]) == (["o", "n"], True)
    for _pass in range(4):
        await store.run_pass(later_ms=60_000)

    for table in ("memory_versions", "memory"):
        [shell] = await store.rows(table, "memory_key = 'k3' AND version = 2")
        assert shell["evidence"] == ""
        assert shell["redaction_reason"] == ANONYMIZED_REASON
        assert int(shell["redacted_at"].replace(tzinfo=UTC).timestamp()) == _T
    assert [value for _v, value, *_ in (await store.versions("k1"))[:2]] == [REDACTED_VALUE] * 2
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed and not ended.behind


@clickhouse
async def test_a_lock_set_after_a_page_was_read_holds_the_stamp(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`spend` is anonymized and unlocked when its page is read, and locked against
    `delete` before the pass sends its stamp. The pass reads the heads again, sends no
    mutation, leaves the version its text and counts the key. Once the key is unlocked,
    the next full lap redacts it. Fails when a stamp names a version of a key locked
    since its page was read."""
    pay = anonymize_scrub.pay

    async def then_locked(org: str, namespace: str, keys: Any) -> Any:
        paid = await pay(org, namespace, keys)
        if keys:
            await store.hold(*_held(_version("n", "spend", 3, None, lock_mode="'no_delete'")))
        return paid

    monkeypatch.setattr(anonymize_scrub, "pay", then_locked)
    await store.hold(*_expired("n", "spend", _OLD))

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 0, "locked_skipped": 1}
    assert (await store.versions("spend"))[0][1] == json.dumps(_OLD)
    assert not any(sent.startswith("ALTER") for sent in _sent(store.written))

    monkeypatch.setattr(anonymize_scrub, "pay", pay)
    await store.hold(*_held(_version("n", "spend", 4, None)))
    outcome = await store.run_pass(later_ms=24 * _HOUR_MS)
    assert outcome == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("spend"))[0][1:3] == (REDACTED_VALUE, ANONYMIZED_HISTORY_REASON)


@clickhouse
async def test_a_key_whose_versions_lie_under_both_names_is_scrubbed_under_both(
    store: _Store,
) -> None:
    """`spend` was written under the namespace's own name with an `anonymize` timer and
    written again under the derived shadow, a move that left its tombstone under the
    first name, and expired there: the shell is under the shadow and the first text under
    the namespace's own name. Each name holds the chunks of its text, and the first an
    operand and a change request. The lap redacts every version below the shell under
    both names, each with the history reason, and deletes the operand, the chunks under
    both names and the request. Fails when a version stored under the key's other name
    keeps its text, or the rows derived from it stay."""
    shadow = "n~derived"
    await store.hold(
        *_held(_version("n", "spend", 1, _LONG, timer=True), _moved("n", "spend", 2, _LONG)),
        *_held(
            _version(shadow, "spend", 3, _OTHER_LONG, timer=True),
            _version(shadow, "spend", 4, None),
        ),
        *await _operands("n", "spend", ("helmet", _LONG)),
        *_chunks_of("n", "spend", _LONG),
        *(
            chunk.replace("'n'", f"'{shadow}'", 1)
            for chunk in _chunks_of("n", "spend", _OTHER_LONG)
        ),
        _request("n", "spend", on=1),
    )
    assert {row[0] for row in await store.held("memory_chunks", "namespace")} == {"n", shadow}

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 3, "locked_skipped": 0}

    assert [(v, value, reason) for v, value, reason, *_ in await store.versions("spend")] == [
        (1, REDACTED_VALUE, ANONYMIZED_HISTORY_REASON),
        (2, REDACTED_VALUE, ANONYMIZED_HISTORY_REASON),
    ]
    under_shadow = await store.versions("spend", shadow)
    assert [(v, value, reason) for v, value, reason, *_ in under_shadow] == [
        (3, REDACTED_VALUE, ANONYMIZED_HISTORY_REASON),
        (4, json.dumps(ANONYMIZED_VALUE), ANONYMIZED_REASON),
    ]
    assert await store.operands() == []
    assert await store.held("memory_chunks", "namespace") == []
    assert await store.held("memory_change_requests", "memory_key") == []
    assert sorted(set(store.marks)) == [("o", "n", "memory"), ("o", shadow, "memory")]


@clickhouse
async def test_a_key_under_one_name_is_scrubbed_under_that_name_alone(store: _Store) -> None:
    """`gear` holds its text and its shell under the derived shadow alone, and `spend`
    under the namespace's own name alone. The lap redacts the version below each shell
    under the name that holds it, and stores no row under the other. Fails when the
    read of both names changes what a key held under one of them loses."""
    shadow = "n~derived"
    await store.hold(*_expired(shadow, "gear", _OLD), *_expired("n", "spend", _OLDER))

    assert await store.run_pass() == {"keys_paid": 2, "versions_stamped": 2, "locked_skipped": 0}

    stored = await store.held("memory_versions", "namespace, memory_key, version, value")
    assert stored == [
        ("n", "spend", 1, REDACTED_VALUE),
        ("n", "spend", 2, json.dumps(ANONYMIZED_VALUE)),
        (shadow, "gear", 1, REDACTED_VALUE),
        (shadow, "gear", 2, json.dumps(ANONYMIZED_VALUE)),
    ]


@clickhouse
async def test_a_key_stamped_under_its_other_name_has_its_deletes_repeated_once(
    store: _Store,
) -> None:
    """`spend` holds its shell under the derived shadow, over a version a redaction
    stamped before the expiry, and its first text under the namespace's own name. The
    lap stamps the versions under the namespace's own name alone, so the shadow holds no
    row stamped since. An operand stored at the key again, as a restore of the derived
    tables brings one back under a stamped version, is deleted by the next lap, which
    takes the key under the name that stores its newest stamp, and the lap after that
    takes no key. Fails when the lap after a stamp repeats no delete for a key whose
    stamp lies under the other name than its shell."""
    shadow = "n~derived"
    await store.hold(
        *_held(_version("n", "spend", 1, _OLD, timer=True), _moved("n", "spend", 2, _OLD)),
        *_held(
            _version(shadow, "spend", 3, _OLDER, timer=True, stamp="pii|admin", at=_T - 30),
            _version(shadow, "spend", 4, None),
        ),
    )
    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 2, "locked_skipped": 0}
    assert [at for *_, at, _sha in await store.versions("spend", shadow)] == [_T - 30, _T]

    await store.hold(*await _operands("n", "spend", ("helmet", _OLD)))
    assert await store.next_lap() == _PAID
    assert await store.operands() == []
    assert _sent(store.written) == ["DELETE FROM loom.derived_facts"]
    assert await store.next_lap() == _NONE


@clickhouse
async def test_a_row_of_its_own_under_the_other_name_is_left_as_stored(store: _Store) -> None:
    """Three keys held under both names with no move between them. `shared` holds a live
    row under the namespace's own name, with an operand and a change request, and a row
    an expiry anonymized under the derived shadow, written later; `kept` holds the same
    the other way round; `both` holds a row an expiry anonymized under each name. The lap
    redacts the version below each shell under the shell's own name: the live rows are
    the rows they were, in the history and as heads, with the operand and the request,
    and each pin that left its key's other name is counted. Fails when a row stored under
    a key's other name that no move left there is read as below the shell."""
    shadow = "n~derived"
    await store.hold(
        *_held(_version("n", "shared", 1, _LIVE)),
        *_held(
            _version(shadow, "shared", 2, _OLD, timer=True), _version(shadow, "shared", 3, None)
        ),
        *_held(_version(shadow, "kept", 1, _LIVE)),
        *_held(_version("n", "kept", 2, _OLD, timer=True), _version("n", "kept", 3, None)),
        *_held(_version("n", "both", 1, _OLDER, timer=True), _version("n", "both", 2, None)),
        *_held(_version(shadow, "both", 3, _OLD, timer=True), _version(shadow, "both", 4, None)),
        *await _operands("n", "shared", ("helmet", _LIVE)),
        _request("n", "shared", on=1),
    )
    live = "value = '" + json.dumps(_LIVE) + "'"
    rows = [await store.rows(table, live) for table in ("memory", "memory_versions")]
    assert [len(found) for found in rows] == [2, 2]

    assert await store.run_pass() == {
        "keys_paid": 3,
        "versions_stamped": 4,
        "locked_skipped": 0,
        "other_names_left": 4,
    }

    assert [await store.rows(table, live) for table in ("memory", "memory_versions")] == rows
    stored = await store.held("memory_versions", "memory_key, namespace, version, value")
    shell = json.dumps(ANONYMIZED_VALUE)
    assert stored == [
        ("both", "n", 1, REDACTED_VALUE),
        ("both", "n", 2, shell),
        ("both", shadow, 3, REDACTED_VALUE),
        ("both", shadow, 4, shell),
        ("kept", "n", 2, REDACTED_VALUE),
        ("kept", "n", 3, shell),
        ("kept", shadow, 1, json.dumps(_LIVE)),
        ("shared", "n", 1, json.dumps(_LIVE)),
        ("shared", shadow, 2, REDACTED_VALUE),
        ("shared", shadow, 3, shell),
    ]
    assert await store.operands() == [("shared", "helmet")]
    assert await store.held("memory_change_requests", "namespace, memory_key") == [("n", "shared")]


def test_a_keys_newest_pin_governs_its_other_name_only_where_a_move_left_it() -> None:
    """A key with a pin under each name. Where a move left the lower pin's name, the
    newest pin governs both names and the lower pin none. Where that name stores a row
    of its own, each pin governs its own name and leaves the other. A key under one name
    whose other name holds no version at or below the pin has one pin, which governs
    both names and leaves nothing."""
    key = ("a", "-", "-", "spend")
    low, top = ("n", *key, 5), ("n~derived", *key, 9)

    assert redaction._governing([low, top], {top[:5]: True}) == ([top], [low[:5]], set())
    assert redaction._governing([low, top], {top[:5]: False}) == (
        [top, low],
        [],
        {top[:5], low[:5]},
    )
    assert redaction._governing([top], {top[:5]: False}) == ([top], [], {top[:5]})
    assert redaction._governing([top], {}) == ([top], [low[:5]], set())


@clickhouse
async def test_the_typed_records_of_a_pin_are_purged_in_one_call(store: _Store) -> None:
    """`spend` was deleted and written again under a new memory id before its expiry, so
    the versions below the shell carry two ids. The typed record purge is called once,
    with every version at or below the shell. Fails when the purge is repeated for each
    memory id the versions carry."""
    earlier = "00000000-0000-0000-0000-0000000000e5"
    await store.hold(
        *_held(
            _version("n", "spend", 1, _OLDER, memory_id=f"'{earlier}'"),
            _version("n", "spend", 2, _OLD, timer=True),
            _version("n", "spend", 3, None),
        )
    )

    assert (await store.run_pass())["versions_stamped"] == 2

    assert store.records == [("spend", _MID, [1, 2, 3], [])]


@clickhouse
async def test_a_change_is_deleted_or_kept_whole(store: _Store) -> None:
    """Three changes on `spend`, anonymized at version 2. The first was asked below the
    shell and decided after the expiry: the ask and the decision are both deleted. The
    second was asked below the shell, rejected before the expiry, and asked again on the
    shell by another requester: both asks and the rejection stay. The third was asked
    on the shell alone and stays. Fails when a decision outlives the asks it answers, or
    when a change that is still asked loses its decision."""
    await store.hold(
        *_expired("n", "spend", _OLD),
        _request("n", "spend", on=1, at=1, mark="decided late"),
        _request("n", "spend", at=9, decided=True, mark="decided late"),
        _request("n", "spend", on=1, at=1, mark="asked again"),
        _request("n", "spend", at=1, decided=True, mark="asked again"),
        _request("n", "spend", on=2, at=3, mark="asked again", by="agent:c"),
        _request("n", "spend", on=2, at=3, mark="on the shell"),
    )
    asked = "fingerprint, requester, base_version"
    assert len(await store.held("memory_change_requests", asked)) == 6

    assert (await store.run_pass())["versions_stamped"] == 1

    again, shell = sha256_value("spendasked again"), sha256_value("spendon the shell")
    assert await store.held("memory_change_requests", asked) == sorted(
        [(again, "", 0), (again, "agent:b", 1), (again, "agent:c", 2), (shell, "agent:b", 2)]
    )


@clickhouse
async def test_a_namespace_that_owes_more_than_a_stamp_carries_holds_no_other(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one version a statement and one key a page, `m` holds three anonymized keys
    and `n`, behind it, one. The first pass stamps a version of `m` and leaves the lap
    past `m`, marked behind; the next pass stamps the key of `n` and ends the lap. The
    lap after it begins at the next pass, inside the hour, and is full: it stamps the
    second version of `m`, and the one after it the third, which ends with no namespace
    behind. Each pass sends one mutation. Fails when the namespace behind waits for the
    whole of the one ahead, or when what that one still owes waits an hour a stamp."""
    keys = ("k1", "k2", "k3")
    for key in keys:
        await store.hold(*_expired("m", key, _OLD))
    await store.hold(*_expired("n", "spend", _OLD))
    _one_version_a_statement(monkeypatch)
    text, one = json.dumps(_OLD), ["ALTER TABLE loom.memory_versions UPDATE"]

    async def held() -> list[str]:
        return [(await store.versions(key, "m"))[0][1] for key in keys]

    assert await store.run_pass() == {"keys_paid": 2, "versions_stamped": 1, "locked_skipped": 0}
    assert _sent(store.written) == one
    assert await held() == [REDACTED_VALUE, text, text]
    past = json.loads(store.cursor)
    assert (past["after"], past["passed"], past["behind"]) == (["o", "m"], False, True)

    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("spend"))[0][1] == REDACTED_VALUE
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed and ended.behind

    # The next lap begins a minute later, not an hour, and is full: it repeats the
    # deletes of the first key and reads the two that still hold their text.
    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 3, "versions_stamped": 1, "locked_skipped": 0}
    assert await held() == [REDACTED_VALUE, REDACTED_VALUE, text]
    second = Cursor.parse(store.cursor)
    assert second is not None and second.full and second.behind and second.after == ("o", "m")
    assert second.daily == second.since == store.now_ms
    assert (await store.run_pass(later_ms=60_000))["versions_stamped"] == 0

    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 4, "versions_stamped": 1, "locked_skipped": 0}
    assert _sent(store.written) == one
    assert await held() == [REDACTED_VALUE] * 3
    last = Cursor.parse(store.cursor)
    assert last is not None and last.passed and last.full and not last.behind
    # No namespace is behind: the lap after this one waits its hour.
    assert await store.run_pass(later_ms=60_000) == _NONE
    assert store.read == []


@clickhouse
async def test_a_statement_the_namespaces_before_filled_does_not_pass_the_next_one_by(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one version a statement, `m` holds one anonymized key and `n`, behind it,
    one. The page of `n` fills the statement, which carries the version of `m` alone:
    the pass stamps it and leaves the lap before `n`, not behind. The next pass stamps
    the key of `n` and ends the lap, and the one after it waits its hour. Fails when a
    namespace is passed by for a stamp that carried none of its versions."""
    await store.hold(*_expired("m", "k1", _OLD), *_expired("n", "k1", _OLD))
    _one_version_a_statement(monkeypatch)

    assert await store.run_pass() == {"keys_paid": 2, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("k1", "n"))[0][1] == json.dumps(_OLD)
    before = json.loads(store.cursor)
    assert (before["after"], before["passed"], before["behind"]) == (["o", "m"], False, False)

    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 0}
    assert (await store.versions("k1", "n"))[0][1] == REDACTED_VALUE
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed and not ended.behind
    assert await store.run_pass(later_ms=60_000) == _NONE


def test_a_cursor_read_back_from_the_status_row_keeps_behind() -> None:
    """A cursor that marks its lap behind is read back so from the text the status row
    stores, and one that does not is read back as not behind. A text with no such field
    is no cursor: the walk starts again."""
    behind = Cursor(5, ("o", "n"), floor=3, full=True, daily=4, rest=9, behind=True)
    assert Cursor.parse(behind.text()) == behind
    level = Cursor(5, ("o", "n"), floor=3, daily=4)
    assert Cursor.parse(level.text()) == level and not level.behind
    stored = json.loads(behind.text())
    del stored["behind"]
    assert Cursor.parse(json.dumps(stored)) is None


@clickhouse
async def test_a_key_with_more_versions_than_one_read_answers_is_stamped_over_laps(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a read, `m` holds a key of five versions below its shell and
    `n`, behind it, an anonymized key. The first pass reads the shell and the two lowest
    versions of the large key, goes on to `n`, and stamps all three; the lap ends behind.
    The next lap follows inside the hour, is full, and stamps the next two versions; the
    third stamps the last and ends with no namespace behind, and the lap after it reads
    the key's first rows again, finds none of them owed and sends nothing. Fails when
    one read answers a key's whole history, when the namespace behind the key waits for
    it, or when a lap that read the key in part is not followed at once."""
    texts = [f"The bike had {n} gears." for n in range(1, 6)]
    await store.hold(*_expired("m", "spend", *texts), *_expired("n", "gear", _OLD))
    monkeypatch.setattr(redaction, "HISTORY_ROWS", 3)

    async def held() -> list[str]:
        return [value for _v, value, *_ in (await store.versions("spend", "m"))[:5]]

    redacted = [REDACTED_VALUE]
    assert await store.run_pass() == {"keys_paid": 2, "versions_stamped": 3, "locked_skipped": 0}
    assert await held() == redacted * 2 + [json.dumps(text) for text in texts[2:]]
    assert (await store.versions("gear"))[0][1] == REDACTED_VALUE
    first = Cursor.parse(store.cursor)
    assert first is not None and first.passed and first.behind

    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 2, "versions_stamped": 2, "locked_skipped": 0}
    assert await held() == redacted * 4 + [json.dumps(texts[4])]
    second = Cursor.parse(store.cursor)
    assert second is not None and second.passed and second.full and second.behind

    outcome = await store.run_pass(later_ms=60_000)
    assert outcome == {"keys_paid": 2, "versions_stamped": 1, "locked_skipped": 0}
    assert await held() == redacted * 5
    third = Cursor.parse(store.cursor)
    assert third is not None and third.passed and not third.behind

    assert await store.next_lap() == {"keys_paid": 2, "versions_stamped": 0, "locked_skipped": 0}
    assert store.written == []
    last = Cursor.parse(store.cursor)
    assert last is not None and last.passed and not last.behind


@clickhouse
async def test_the_versions_of_a_locked_key_do_not_count_against_the_keys_after_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a read, `held` holds four texts below a shell whose head
    refuses `delete`, and `spend`, after it in the same page, one. The first read
    answers the two shells and a version of `held`, so both keys are read in part. The
    lap leaves `held` whole, with its operand, and counts it, reads `spend` again
    without it and redacts its version, and does not end behind. Fails when a locked
    key loses a row, holds the keys after it, or keeps laps following one another."""
    texts = [f"The bike had {n} gears." for n in range(1, 5)]
    await store.hold(
        *_expired("n", "held", *texts, lock_mode="'no_delete'"),
        *_expired("n", "spend", _OLD),
        *await _operands("n", "held", ("helmet", texts[0])),
    )
    monkeypatch.setattr(redaction, "HISTORY_ROWS", 3)

    assert await store.run_pass() == {"keys_paid": 1, "versions_stamped": 1, "locked_skipped": 1}

    assert [value for _v, value, *_ in (await store.versions("held"))[:4]] == [
        json.dumps(text) for text in texts
    ]
    assert await store.operands() == [("held", "helmet")]
    assert (await store.versions("spend"))[0][1:3] == (REDACTED_VALUE, ANONYMIZED_HISTORY_REASON)
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed and not ended.behind


@clickhouse
@pytest.mark.parametrize(
    "refusal",
    [
        ValueError("a statement the store refuses"),
        DatabaseError("Code: 241. DB::Exception: Memory limit (for query) exceeded"),
    ],
    ids=["refused", "past its own memory bound"],
)
async def test_a_key_whose_read_fails_alone_is_stepped_past_and_its_page_is_paid(
    store: _Store, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    """With two keys a page, the first page of `n` holds `bad`, whose versions no read
    answers, and `k1`; a second page holds `k2`. The page fails, so its keys are taken
    one at a time: `bad` fails alone, is noted on the pass and counted, and the lap goes
    on: `k1` and `k2` are redacted and the lap ends. The log names the org and the
    namespace and not the key. Fails when one key holds the keys of its page, or the
    pages after it in its namespace."""
    answer = redaction.history_of_keys

    async def failing(org: str, namespace: str, keys: Any, **how: Any) -> Any:
        if any(key[3] == "bad" for key in keys):
            raise refusal
        return await answer(org, namespace, keys, **how)

    monkeypatch.setattr(redaction, "history_of_keys", failing)
    monkeypatch.setattr(redaction, "OPERAND_PAGE", 2)
    for key in ("bad", "k1", "k2"):
        await store.hold(*_expired("n", key, _OLD))
    logged: list[str] = []
    monkeypatch.setattr(
        anonymize_scrub.log, "warning", lambda text, *args: logged.append(text % args)
    )

    assert await store.run_pass() == {
        "keys_paid": 2,
        "versions_stamped": 2,
        "locked_skipped": 0,
        "keys_left": 1,
    }
    assert [what for what, _class, _text in store.noted] == ["key"]
    assert [(await store.versions(key))[0][1] for key in ("bad", "k1", "k2")] == [
        json.dumps(_OLD),
        REDACTED_VALUE,
        REDACTED_VALUE,
    ]
    ended = Cursor.parse(store.cursor)
    assert ended is not None and ended.passed
    assert any("o/n" in line for line in logged) and not any("bad" in line for line in logged)


@clickhouse
async def test_a_refusal_for_the_memory_other_queries_share_ends_the_pass(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of a page's versions is refused for the server's whole memory, which
    other queries share, on both attempts. The failure is the store's: the pass ends
    with it, no key is stepped past or counted, the cursor stays before the namespace
    and the version keeps its text."""
    shared = "Code: 241. DB::Exception: Memory limit (total) exceeded: would use 9 GiB"

    async def failing(*_args: Any, **_how: Any) -> Any:
        raise DatabaseError(shared)

    monkeypatch.setattr(redaction, "history_of_keys", failing)
    await store.hold(*_expired("n", "spend", _OLD))

    with pytest.raises(DatabaseError, match="total"):
        await store.run_pass()
    assert store.noted == [] and json.loads(store.cursor)["after"] == []
    assert (await store.versions("spend"))[0][1] == json.dumps(_OLD)


@clickhouse
async def test_a_key_the_scrub_stamped_counts_as_redacted_for_a_decision_move(
    store: _Store,
) -> None:
    """Two keys the extractor wrote, each anonymized. The lap stamps the version below
    the shell of `note:a`, which holds one; `note:b` holds its shell alone. The read a
    decision move asks for the keys a redaction reached names `note:a` and not
    `note:b`: the scrub deleted the first key's change requests below its shell, and a
    shell with nothing stamped below it deleted none."""
    extractor = (EXTRACTOR_AGENT, "-", "-")
    await store.hold(
        *_expired("n", "note:a", _OLD, who=extractor),
        *_held(_version("n", "note:b", 1, None, who=extractor)),
    )
    keys = ["note:a", "note:b"]
    assert await decision_move_store.redacted_keys("o", "n", keys, ch=store.ch) == set()

    assert (await store.run_pass())["versions_stamped"] == 1

    assert await decision_move_store.redacted_keys("o", "n", keys, ch=store.ch) == {"note:a"}


def _read_figures(ch: KeptCH, sql: str, params: dict[str, Any]) -> tuple[int, int]:
    """The rows and the bytes ClickHouse read to answer `sql`."""
    lines = _output([], sql, params, path=ch.path, fmt="JSONEachRowWithProgress")
    progress = [line for line in lines if "progress" in line][-1]["progress"]
    return int(progress["read_rows"]), int(progress["read_bytes"])


@clickhouse
async def test_the_reads_of_a_lap_stay_inside_their_namespace_and_their_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over four namespaces of several granules each, a tenth of whose keys an expiry
    anonymized: the read of the next namespace reads no row before its bound; a page of
    candidates reads its namespace alone, once without `full` and less than all of it,
    twice with `full`; the reads of a page's versions and the count of a stamp read the
    granules of the keys they name, not the namespace, under both names the keys are
    held under."""
    rows = 40 * _GRANULE
    keys = rows // 4
    place = (
        f"['o', 'o', 'p', 'p'][intDiv(number, {rows}) + 1], "
        f"['n', 'z', 'a', 'm'][intDiv(number, {rows}) + 1], 'a', '-', '-', "
        f"concat('k', leftPad(toString(intDiv(number % {rows}, 4)), 5, '0'))"
    )
    # Four versions a key: three texts, the last with the timer, and for every tenth
    # key a shell in place of a fourth text.
    at, tenth = "number % 4", f"intDiv(number % {rows}, 4) % 10 = 0"
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, value, memory_id, content_sha256, version, redacted_at, "
        f"redaction_reason, on_expire, expires_at) SELECT {place}, 'semantic', '\"x\"', "
        f"generateUUIDv4(), if({at} = 3 AND {tenth}, '{ANONYMIZED_SHA}', '{sha256_value(_OLD)}'), "
        f"{at} + 1, if({at} = 3 AND {tenth}, toDateTime({_T}), NULL), "
        f"if({at} = 3 AND {tenth}, '{ANONYMIZED_REASON}', ''), "
        f"if({at} = 2, 'anonymize', ''), if({at} = 2, toDateTime({_T - 60}), NULL) "
        f"FROM numbers({4 * rows})",
    )
    sent: list[tuple[str, dict[str, Any]]] = []
    read_all = ch.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        sent.append((sql, dict(params or {})))
        return await read_all(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", query_all)
    figures: dict[str, tuple[int, int]] = {}

    for full in (False, True):
        sent.clear()
        found = [("", "")]
        while following := await redaction.anonymized_namespace(
            found[-1], since=0, full=full, ch=ch
        ):
            found.append(following)
        assert found[1:] == [("o", "n"), ("o", "z"), ("p", "a"), ("p", "m")]
        bounds = [_read_figures(ch, *read) for read in sent[:-1]]
        most = [past * rows + _GRANULE for past in (4, 3, 2, 1)]
        assert all(n <= m for (n, _b), m in zip(bounds, most, strict=True)), bounds
        figures[f"namespace full={full}"] = bounds[1]

        sent.clear()
        page = await redaction.anonymized_candidates(
            "o", "z", ("", "", "", ""), since=0, full=full, ch=ch
        )
        assert (
            page
            == [("a", "-", "-", f"k{i:05d}") for i in range(0, keys, 10)][: redaction.OPERAND_PAGE]
        )
        figures[f"candidates full={full}"] = _read_figures(ch, *sent[-1])
        # The full rule reads the namespace once more, for its shells' cleared columns.
        assert figures[f"candidates full={full}"][0] <= (1 + full) * (rows + 2 * _GRANULE)

    sent.clear()
    pins = await redaction.history_of_keys("o", "z", page, ch=ch)
    below = [("z", 1), ("z", 2), ("z", 3)]
    assert [(pin.version, len(pin.below), pin.owed()) for pin in pins] == [(4, 3, below)] * len(
        page
    )
    assert not any(pin.cut or pin.apart for pin in pins) and len(sent) == 3
    assert redaction.HISTORY_ROWS == 20_000
    # The read of the pins reads the keys' granules once for the shells and once for
    # the rows below them; the read of the keys' other name finds no granule of theirs;
    # the read of the versions reads the keys' granules once more for the pin rows.
    figures["pins"] = _read_figures(ch, *sent[0])
    figures["other name"] = _read_figures(ch, *sent[1])
    figures["history"] = _read_figures(ch, *sent[2])
    assert figures["pins"][0] <= 2 * len(page) * _GRANULE
    assert figures["other name"][0] <= _GRANULE
    assert figures["history"][0] <= 2 * len(page) * _GRANULE

    owed = [("o", name, *pin.key, version) for pin in pins for name, version in pin.owed()]
    assert redaction.one_stamp(owed) == owed
    sent.clear()
    counts = await redaction.stamp_history(
        owed, datetime.fromtimestamp(_T + 600, UTC).replace(tzinfo=None), ch=ch
    )
    assert counts == {"loom.memory": 0, "loom.memory_versions": len(owed)}
    count = next(read for read in sent if "loom.memory_versions" in read[0])
    figures["stamp count"] = _read_figures(ch, *count)
    assert figures["stamp count"][0] <= len(page) * _GRANULE
    assert await redaction.stamp_history(
        owed, datetime.fromtimestamp(_T + 900, UTC).replace(tzinfo=None), ch=ch
    ) == {
        "loom.memory": 0,
        "loom.memory_versions": 0,
    }
    # Without `full` a page reads the stamped rows alone past the stamp column.
    assert figures["candidates full=False"][1] < figures["candidates full=True"][1], figures


def test_the_scrub_runs_as_the_worker_the_registry_names() -> None:
    """The supervisor runs the scrub as `anonymized_history_scrub`, every five minutes,
    under the ClickHouse authority alone, with the pass deadline the module names."""
    [row] = [w for w in registry._WORKERS if w.name == anonymized_history.WORKER]
    assert anonymized_history.WORKER == "anonymized_history_scrub"
    assert (row.module, row.enabled, row.interval) == (anonymized_history.__name__, None, 300)
    assert row.runs_under == "clickhouse"
    assert registry.pass_deadline_seconds(anonymized_history.WORKER) == 900.0
    assert anonymized_history.MAX_PASS_SECONDS == 900.0
