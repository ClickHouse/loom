"""memory.redact scrubs every column that holds a version's text.

The version row carries its text in `value`, `value_json` (which the FINAL
projection renders when it is populated), `evidence`, `entities` and
`concepts`, and a reviewer's `rejection_reason` can quote it, on loom.memory
and on the memory_versions mirror. The key's
embedding and chunk rows carry the text once more, per key, and a shared copy's
`value` is rewritten with the same placeholder. A decision's typed record holds
the version's fields in the four record tables. The columns are listed in
`memory_repo.redaction`. These tests read the statements a redaction issues
from a stub client, apply their assignments to real rows, and check that no
copy of the text survives, including the row that namespace.rollback would
reinstate. CH-free.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors.index import state as index_state
from server.memory import store as mr
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import redaction
from server.memory.store.rows import MEMORY_PERSISTED_COLS
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.memory_rows import projection_row
from tests.unit.schema_ddl import column_names

# The time of the delete an apply's tombstone carries (`restore_carry_trace`).
_CARRIED_AT = datetime(2026, 1, 2)

SECRET = "ssn 078-05-1120"
_MID = "33333333-3333-3333-3333-333333333333"


class _StubCH:
    def __init__(self, live: dict[str, list[Any]] | None = None) -> None:
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.live = live or {}

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.statements.append((sql, dict(params or {})))

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"n": 1}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "AS deleted" in sql:
            return []  # the key's history: no version after the redacted one
        table = "embeddings" if "memory_embeddings" in sql else "chunks"
        return [{"t": t} for t in self.live.get(table, [])]


def _table(sql: str) -> str:
    m = re.search(r"ALTER TABLE (\S+)", sql)
    assert m, sql
    return m.group(1)


def _assignments(sql: str) -> dict[str, str]:
    flat = " ".join(sql.split())
    body = flat.split(" UPDATE ", 1)[1].rsplit(" WHERE ", 1)[0]
    parts = re.split(r",\s*(?=\w+\s*=)", body)
    return {p.split("=", 1)[0].strip(): p.split("=", 1)[1].strip() for p in parts}


def _literal(expr: str) -> Any:
    if expr == "[]":
        return []
    if expr.startswith("'"):
        return expr[1:-1]
    if expr.isdigit():
        return int(expr)
    return expr  # a bound parameter; not text


async def _redact() -> list[tuple[str, dict[str, Any]]]:
    ch = _StubCH()
    await mr.redact_versions(
        ("acme", "n", "a", "u1", "-", "customer"),
        _MID,
        17,
        when=datetime(2026, 1, 1),
        reason_blob="pii|admin",
        head=None,
        profiles=[],
        ch=ch,
    )
    return ch.statements


def _stored_text_columns(table: str) -> set[str]:
    """The stored columns of a version row that hold its text or quote it."""
    return {
        c
        for c in column_names(table, materialized=False)
        if c in {"value", "value_json", "evidence", "rejection_reason", "entities", "concepts"}
    }


async def test_both_version_tables_scrub_every_text_column() -> None:
    statements = await _redact()
    assert [_table(s) for s, _ in statements] == ["loom.memory", "loom.memory_versions"]
    for sql, params in statements:
        cols = set(_assignments(sql))
        name = _table(sql).removeprefix("loom.")
        assert _stored_text_columns(name) <= cols, sorted(_stored_text_columns(name) - cols)
        assert {"redacted_at", "redaction_reason"} <= cols
        # Only the named version and its later copies on the key (none here): the other
        # versions share the memory_id.
        assert "memory_id = {mid:UUID}" in sql and "(version = {v:UInt64}" in sql
        assert (params["v"], params["last"]) == (17, 17)


# The status of the key's head, which its search rows do not hold (`_recorded_reemits`).
_HEAD_STATUS = "conflicted"


def _recorded_reemits(
    monkeypatch: pytest.MonkeyPatch, *tags: list[str], written: bool = True
) -> list[tuple[list[list[str]], dict[str, Any]]]:
    """The key's search rows `scrub_beside_value` re-emits, by their tags, and with what:
    the key's live rows hold each of `tags`, one row each, of the text of the key's head,
    whose status is another. Each re-emitted row is built as the insert would write it,
    and holds what the overrides set; without `written`, the insert takes none."""
    from server.memory.store import embeddings, reads
    from tests.unit.test_embedding_reemit import _LIVE

    calls: list[tuple[list[list[str]], dict[str, Any]]] = []
    identity = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")

    async def live(ch: Any, **key: Any) -> list[dict[str, Any]]:
        assert tuple(key[c] for c in identity) == _KEY
        return [_LIVE | dict(zip(identity, _KEY, strict=True)) | {"tags": list(t)} for t in tags]

    async def reemit(rows: list[dict[str, Any]], overrides: dict[str, Any], *, ch: Any) -> int:
        for row in rows:
            copy = embeddings._copy_row(row, overrides)
            assert copy is not None and copy["version"] == row["version"] + 1
            assert {c: copy[c] for c in overrides} == overrides
            assert copy["content_excerpt"] == row["content_excerpt"]
        calls.append(([r["tags"] for r in rows], overrides))
        return len(rows) if written else 0

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        assert list(keys) == [_KEY]
        head = SimpleNamespace(status=_HEAD_STATUS, content_sha256=_LIVE["content_sha256"])
        return {_KEY: head}

    monkeypatch.setattr(embeddings, "live_embedding_rows_for_key", live)
    monkeypatch.setattr(embeddings, "reemit_rows", reemit)
    monkeypatch.setattr(reads, "memory_rows_by_identity_keys", heads)
    return calls


@pytest.mark.parametrize(("quotes", "terms"), [(True, True), (True, False), (False, True)])
async def test_the_beside_value_scrub_clears_the_rest_of_what_the_scrub_clears(
    monkeypatch: pytest.MonkeyPatch, quotes: bool, terms: bool
) -> None:
    """`scrub_beside_value`, for a restored head whose value the store's head serves: the
    text columns the scrub clears but the value's two, and the set-aside note it drops,
    its quotes or its terms as asked, on the named version of the key alone, in both
    version tables, once a count finds it holds some of them. The key's search rows, which
    copy the head's terms and tags, are re-emitted first: without the terms, every row,
    when the terms go, and without the note, each row that holds one, when the quotes go.
    loom.memory, whose head tells a run again it is not done, is rewritten last."""
    reemits = _recorded_reemits(monkeypatch, _TAGS, _KEPT)
    ch = _StubCH()
    assert (
        await redaction.scrub_beside_value(_KEY, _MID, 17, quotes=quotes, terms=terms, ch=ch) == 2
    )
    cleared: dict[str, Any] = {"entities": [], "concepts": []} if terms else {}
    noted = cleared | ({"tags": _KEPT} if quotes else {})
    # With the head's status: the write refuses a search row whose status is another.
    status = {"status": _HEAD_STATUS}
    assert reemits == [([_TAGS], noted | status)] + ([([_KEPT], cleared | status)] if terms else [])
    assert [_table(sql) for sql, _ in ch.statements] == ["loom.memory_versions", "loom.memory"]
    for sql, params in ch.statements:
        name = _table(sql).removeprefix("loom.")
        assigned = _assignments(sql)
        assert set(assigned) == _stored_text_columns(name) - {"value", "value_json"} | {"tags"}
        for col, expr in assigned.items():
            flag = "{terms:Bool}" if col in ("entities", "concepts") else "{quotes:Bool}"
            assert expr.startswith(f"if({flag}, ") and expr.endswith(f", {col})"), expr
            part = redaction.HOLDS_TERMS if flag == "{terms:Bool}" else redaction.HOLDS_QUOTES
            assert col in part
        assert redaction.HOLDS_QUOTES in sql and redaction.HOLDS_TERMS in sql
        assert "memory_id = {mid:UUID} AND version = {v:UInt64}" in sql
        assert (params["v"], params["ns"], params["key"]) == (17, "shop", "customer")
        assert (params["quotes"], params["terms"]) == (quotes, terms)


async def test_a_search_row_the_beside_value_scrub_cannot_write_fails_it_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search row of the head's text that the insert does not take keeps what the
    scrub clears: the call raises before it rewrites a version row, so a run again finds
    the head holding it and reaches the row."""
    _recorded_reemits(monkeypatch, _TAGS, written=False)
    ch = _StubCH()
    with pytest.raises(redaction.SearchRowUnwritten):
        await redaction.scrub_beside_value(_KEY, _MID, 17, quotes=True, terms=True, ch=ch)
    assert ch.statements == []


class _FailsOnce:
    """A client whose first rewrite of `table` fails, as a mutation that times out."""

    def __init__(self, ch: Any, table: str) -> None:
        self.ch, self.table, self.failed = ch, table, False

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        if not self.failed and sql.startswith(f"ALTER TABLE {self.table} UPDATE"):
            self.failed = True
            raise TimeoutError(f"{self.table} mutation timed out")
        await self.ch.execute(sql, params)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return list(await self.ch.query_all(sql, params))

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return await self.ch.query_one(sql, params)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_beside_value_scrub_keeps_the_value_and_clears_what_it_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On clickhouse-local: equal values need not share their evidence. The named version
    keeps its value and loses its quotes in both version tables, and keeps its terms when
    they are not asked for; an older version of the key keeps its own. A run that fails
    on loom.memory, after memory_versions, is finished by the next; a run after that
    rewrites nothing. With the terms asked for, they go too, and the search rows are
    re-emitted once."""
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    org, namespace, agent, user_id, session_id, key = _KEY

    def insert(table: str, version: int, evidence: str) -> str:
        return (
            f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_type, value, memory_id, content_sha256, version, evidence, "
            "rejection_reason, entities, concepts, tags) VALUES "
            f"('{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}', "
            f"'semantic', '\"approved\"', '{_MID}', '{_TEXT_SHA}', {version}, '{evidence}', "
            f"'{_REASON}', ['078-05-1120'], ['ssn'], {_TAGS!r})"
        )

    async def stored(ch: Any, table: str) -> dict[int, Any]:
        got = await ch.query_all(
            "SELECT version, value, evidence, rejection_reason, entities, concepts, tags "
            f"FROM loom.{table} ORDER BY version"
        )
        return {int(r["version"]): r for r in got}

    tables = ("memory", "memory_versions")
    rows = [insert("memory_versions", 1, "an older quote")]
    rows += [insert(t, 2, f"said: {SECRET}") for t in tables]
    ch = _StatefulLocalCH(*(ddl(t) for t in tables), *rows)
    reemits = _recorded_reemits(monkeypatch, _KEPT)
    quotes = {"quotes": True, "terms": False}
    with pytest.raises(TimeoutError):
        await redaction.scrub_beside_value(
            _KEY, _MID, 2, **quotes, ch=_FailsOnce(ch, "loom.memory")
        )
    assert (await stored(ch, "memory_versions"))[2]["evidence"] == ""
    assert (await stored(ch, "memory"))[2]["evidence"] == f"said: {SECRET}"
    # The run again rewrites the row the failed one left: loom.memory's.
    assert await redaction.scrub_beside_value(_KEY, _MID, 2, **quotes, ch=ch) == 1
    assert await redaction.scrub_beside_value(_KEY, _MID, 2, **quotes, ch=ch) == 0
    assert reemits == []
    for table in tables:
        held = await stored(ch, table)
        kept = {"entities": ["078-05-1120"], "concepts": ["ssn"]}
        assert held[2] == {
            "version": 2,
            "value": '"approved"',
            "evidence": "",
            "rejection_reason": "",
            **kept,
            "tags": _KEPT,
        }, table
        if table == "memory_versions":
            assert (held[1]["evidence"], held[1]["rejection_reason"]) == ("an older quote", _REASON)
            assert held[1]["tags"] == _TAGS
    terms = {"quotes": False, "terms": True}
    assert await redaction.scrub_beside_value(_KEY, _MID, 2, **terms, ch=ch) == 2
    assert await redaction.scrub_beside_value(_KEY, _MID, 2, **terms, ch=ch) == 0
    assert len(reemits) == 1
    for table in tables:
        assert (await stored(ch, table))[2]["entities"] == [], table


@pytest.mark.parametrize("written", [1, 0])
async def test_a_head_s_search_row_takes_its_terms_and_status_or_the_call_fails(
    monkeypatch: pytest.MonkeyPatch, written: int
) -> None:
    """`reemit_head_terms`, for a restored copy: a live private search row of the head's
    text that names an entity the head does not, and another status, is re-emitted with
    the head's terms and status, since the write refuses a search row whose status is not
    its head's. A row the write did not take raises: it keeps what the redaction
    removed."""
    from server.memory.store import embeddings
    from tests.unit.test_embedding_reemit import _LIVE

    identity = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    row = _LIVE | dict(zip(identity, _KEY, strict=True))
    row |= {"entities": ["078-05-1120"], "status": "conflicted"}
    calls: list[dict[str, Any]] = []

    async def live(ch: Any, **key: Any) -> list[dict[str, Any]]:
        return [row]

    async def reemit(rows: list[dict[str, Any]], overrides: dict[str, Any], *, ch: Any) -> int:
        calls.append(overrides)
        return written

    monkeypatch.setattr(embeddings, "live_embedding_rows_for_key", live)
    monkeypatch.setattr(embeddings, "reemit_rows", reemit)
    head = SimpleNamespace(
        content_sha256=row["content_sha256"], entities=[], concepts=[], tags=[], status="active"
    )
    assert await redaction.reemit_head_terms(_KEY, head, apply=False, ch=_StubCH())
    assert calls == []
    if written:
        assert await redaction.reemit_head_terms(_KEY, head, apply=True, ch=_StubCH())
    else:
        with pytest.raises(redaction.SearchRowUnwritten):
            await redaction.reemit_head_terms(_KEY, head, apply=True, ch=_StubCH())
    assert calls == [{"entities": [], "concepts": [], "status": "active", "tags": ["t"]}]


# A head's value long enough that its excerpt is clipped.
_LONG = "approved " * 200


def _unhashed_head_rows(
    monkeypatch: pytest.MonkeyPatch, value: str, excerpt: str, entities: list[str]
) -> tuple[Any, list[tuple[list[dict[str, Any]], dict[str, Any]]]]:
    """A live head of `value` at `_KEY` with no entities and a real content hash, the key's
    one live private search row stored without a hash, with `excerpt`, `entities` and the
    note of `_TAGS`, and the re-emits written, each as the rows and overrides it took."""
    from server.memory.store import embeddings, reads
    from tests.unit.test_embedding_reemit import _LIVE

    identity = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    row = _LIVE | dict(zip(identity, _KEY, strict=True)) | {"tags": _TAGS}
    row |= {"content_sha256": "", "content_excerpt": excerpt, "entities": entities}
    head = SimpleNamespace(
        memory_key=_KEY[-1],
        memory_type="semantic",
        value=value,
        value_text=json.dumps(value),
        content_sha256=_TEXT_SHA,
        entities=[],
        concepts=[],
        tags=[],
        status="active",
    )
    calls: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []

    async def live(ch: Any, **key: Any) -> list[dict[str, Any]]:
        return [dict(row)]

    async def reemit(rows: list[dict[str, Any]], overrides: dict[str, Any], *, ch: Any) -> int:
        calls.append((rows, overrides))
        return len(rows)

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        return {_KEY: head}

    monkeypatch.setattr(embeddings, "live_embedding_rows_for_key", live)
    monkeypatch.setattr(embeddings, "reemit_rows", reemit)
    monkeypatch.setattr(reads, "memory_rows_by_identity_keys", heads)
    return head, calls


# A head's value, its search row's excerpt, and whether the excerpt proves the row of the
# head's text.
_EXCERPTS = [
    pytest.param("approved", '"approved" (#customer)', True, id="the head's"),
    pytest.param("approved", "approved", False, id="another build's"),
    pytest.param(
        _LONG,
        build_excerpt(json.dumps(_LONG), memory_key="customer"),
        False,
        id="the head's clipped",
    ),
]


@pytest.mark.parametrize(("value", "excerpt", "proved"), _EXCERPTS)
async def test_a_search_row_without_a_hash_is_the_head_s_by_its_whole_excerpt(
    monkeypatch: pytest.MonkeyPatch, value: str, excerpt: str, proved: bool
) -> None:
    """`reemit_head_terms`: a live private search row stored without a content hash that
    names an entity the head does not is of the head's text when its excerpt is the one
    the head's value builds, whole, which the row's vector embeds too. It is re-emitted
    with the head's terms, status and hash: the write refuses a row whose hash does not
    hash its head's value. Another build's excerpt of the text, or a clipped one, which
    starts every text that starts so, proves no text: the call raises with or without
    `apply` and writes nothing, so the entry fails. A row without a hash that names
    nothing the head does not is left."""
    from server.memory.store import embeddings

    head, calls = _unhashed_head_rows(monkeypatch, value, excerpt, ["078-05-1120"])
    for apply in (False, True):
        if not proved:
            with pytest.raises(redaction.SearchRowUnproven):
                await redaction.reemit_head_terms(_KEY, head, apply=apply, ch=_StubCH())
        else:
            assert await redaction.reemit_head_terms(_KEY, head, apply=apply, ch=_StubCH())
    if proved:
        ((rows, overrides),) = calls
        copy = embeddings._copy_row(rows[0], overrides)
        assert copy is not None
        assert (copy["content_sha256"], copy["content_excerpt"]) == (_TEXT_SHA, excerpt)
        assert (copy["entities"], copy["status"], copy["tags"]) == ([], "active", _KEPT)
    else:
        assert calls == []
    head, calls = _unhashed_head_rows(monkeypatch, value, "approved", [])
    head.tags = [_TAGS[-1]]
    assert not await redaction.reemit_head_terms(_KEY, head, apply=True, ch=_StubCH())
    assert calls == []


@pytest.mark.parametrize(("value", "excerpt", "proved"), _EXCERPTS)
async def test_the_beside_value_scrub_gives_a_search_row_without_a_hash_the_head_s(
    monkeypatch: pytest.MonkeyPatch, value: str, excerpt: str, proved: bool
) -> None:
    """`scrub_beside_value`: a search row stored without a content hash whose excerpt is
    the one the head's value builds, whole, is re-emitted without what is cleared and with
    the head's hash, which the write requires of it. One whose excerpt proves no text and
    that holds what is cleared fails the call before any search or version row is
    written, so a run again finds the head holding it."""
    from server.memory.store import embeddings

    calls = _unhashed_head_rows(monkeypatch, value, excerpt, ["078-05-1120"])[1]
    ch = _StubCH()
    if not proved:
        with pytest.raises(redaction.SearchRowUnproven):
            await redaction.scrub_beside_value(_KEY, _MID, 17, quotes=True, terms=True, ch=ch)
        assert (calls, ch.statements) == ([], [])
        return
    assert await redaction.scrub_beside_value(_KEY, _MID, 17, quotes=True, terms=True, ch=ch)
    ((rows, overrides),) = calls
    copy = embeddings._copy_row(rows[0], overrides)
    assert copy is not None
    assert (copy["content_sha256"], copy["entities"], copy["tags"]) == (_TEXT_SHA, [], _KEPT)
    assert [_table(sql) for sql, _ in ch.statements] == ["loom.memory_versions", "loom.memory"]


async def test_a_rollback_to_a_redacted_version_never_revives_the_object() -> None:
    """namespace.rollback reinstates a mirror row through fetch_version_rows
    (hydrate) and build_memory_version_row: the new head must carry no text, and no
    reason that quotes it. The row stays rejected."""
    stored = projection_row(
        org="acme",
        namespace="shop",
        memory_key="customer",
        memory_id=_MID,
        version=17,
        value=json.dumps({"note": SECRET}),
        value_json=json.dumps({"note": SECRET}),
        evidence=f"said: {SECRET}",
        status="rejected",
        rejection_reason=f"wrong: {SECRET}",
        entities=["078-05-1120"],
        concepts=["ssn"],
    )
    sql = next(s for s, _ in await _redact() if "memory_versions" in s)
    for col, expr in _assignments(sql).items():
        if col in stored and not expr.startswith("{"):
            stored[col] = _literal(expr)
    # The mirror row as SELECT * returns it: `value` is the stored text.
    mirror_row = {k: v for k, v in stored.items() if k != "value_text"}
    reinstated = mr.build_memory_version_row(mr.rows._hydrate(mirror_row), version=99)
    assert set(reinstated) >= set(MEMORY_PERSISTED_COLS)
    assert reinstated["value_json"] in ("{}", "")
    assert reinstated["value"] == redaction.REDACTED_VALUE
    assert (reinstated["status"], reinstated["rejection_reason"]) == ("rejected", "")
    assert SECRET not in repr(reinstated)


_KEY = ("acme", "shop", "a", "u1", "-", "customer")
_TEXT_SHA, _OTHER_SHA = "a" * 64, "b" * 64
_REASON = f"wrong: {SECRET}"
# The versions of one key, in both version tables: (version, content hash, rejection
# reason, the reason of an earlier redaction or None).
_VERSIONS = (
    (1, _TEXT_SHA, "", None),  # the write a redaction names
    (2, _TEXT_SHA, _REASON, None),  # its rejection: a copy of the text, with a reason
    (3, _TEXT_SHA, _REASON, "first|admin"),  # a copy redacted with its reason left
    (4, _TEXT_SHA, "", "first|admin"),  # a copy redacted whole
    (5, _OTHER_SHA, "wrong: other text", None),  # other text, rejected for its own reason
)
# The user's profile, built from the memory: a version redacted with its reason left.
_PROFILE_VERSION = 6
_PROFILE_MID = "44444444-4444-4444-4444-444444444444"


def _version_rows(table: str) -> list[str]:
    """One insert a version of the key: loom.memory folds the rows of one insert into the
    newest. The profile version is a row of another key and shares the last insert: as a
    part of its own it starts a merge, which folds the key's versions before the read."""
    org, namespace, agent, user_id, session_id, key = _KEY
    insert = (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, status, rejection_reason, "
        "redacted_at, redaction_reason, source_trace) VALUES "
    )
    rows = [
        f"('{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}', 'semantic', "
        f"'{redaction.REDACTED_VALUE if first else SECRET}', '{_MID}', '{sha}', {version}, "
        f"'{'active' if version == 1 else 'rejected'}', '{reason}', "
        f"{'toDateTime(1700000000)' if first else 'NULL'}, '{first or ''}', '')"
        for version, sha, reason, first in _VERSIONS
    ]
    rows[-1] += (
        f", ('{org}', '{namespace}', '-', '{user_id}', '-', 'structured_profile', 'profile', "
        f"'{redaction.REDACTED_VALUE}', '{_PROFILE_MID}', '{_OTHER_SHA}', {_PROFILE_VERSION}, "
        f"'rejected', '{_REASON}', toDateTime(1700000000), 'first|admin', "
        f"'profile.fold:structured_profile:{_MID}')"
    )
    return [insert + row for row in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_clears_the_reason_of_each_version_it_reaches() -> None:
    """A reviewer's reason can quote the value it rejects, so the scrub of a version
    clears it with the text, on both version tables. The redaction of the first write
    reaches the rejection that copied its text and leaves a version with other text its
    reason; every row keeps its status. A copy or a profile version that an earlier
    redaction left its reason on is scrubbed again and takes this call's reason; a copy
    redacted whole keeps its first. Fails when a scrub leaves a reason on a version it
    rewrites, when it clears the reason of a version with other text, or when a repeat
    skips a redacted copy or profile version that still holds one."""
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    tables = ("memory", "memory_versions")
    ch = _StatefulLocalCH(
        *(ddl(t) for t in tables), *(row for t in tables for row in _version_rows(t))
    )
    copies = await redaction.redact_versions(
        _KEY,
        _MID,
        1,
        when=datetime(2026, 1, 1),
        reason_blob="again|admin",
        head=None,
        profiles=[],
        ch=ch,
    )
    assert copies == [2, 3, 4]
    for table in tables:
        rows = await ch.query_all(
            "SELECT version, status, rejection_reason, redaction_reason, value "
            f"FROM loom.{table} ORDER BY version"
        )
        stored = {int(r["version"]): r for r in rows}
        assert {v: r["rejection_reason"] for v, r in stored.items()} == {
            1: "",
            2: "",
            3: "",
            4: "",
            5: "wrong: other text",
            _PROFILE_VERSION: "",
        }, table
        assert [r["status"] for r in rows] == ["active", *["rejected"] * 5], table
        assert {v: r["redaction_reason"] for v, r in stored.items()} == {
            1: "again|admin",
            2: "again|admin",
            3: "again|admin",
            4: "first|admin",
            5: "",
            _PROFILE_VERSION: "again|admin",
        }, table
        assert stored[5]["value"] == SECRET and SECRET not in str(
            [r for v, r in stored.items() if v != 5]
        ), table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_key_with_thousands_of_copies_binds_fields_that_fit() -> None:
    """Each touch, lock or verification of a key writes a copy of its text, and a redaction
    reaches them all. With 7,000 copies at nanosecond versions every bound field stays
    within `ch_params.FIELD_BYTES` (ClickHouse refuses a longer form field, and every retry
    would fail the same way), every copy is scrubbed and the version with other text after
    them keeps it. Fails when the copies are bound one entry each."""
    from server.core import ch_params
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    org, namespace, agent, user_id, session_id, key = _KEY
    first, n_copies = 1_700_000_000_000_000_000, 7000
    tables = ("memory", "memory_versions")
    # The named version, its copies, then a version with other text.
    is_copy = f"number <= {n_copies}"
    inserts = [
        f"INSERT INTO loom.{t} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version) SELECT "
        f"'{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}', 'semantic', "
        f"if({is_copy}, '{SECRET}', 'other text'), '{_MID}', "
        f"if({is_copy}, '{_TEXT_SHA}', '{_OTHER_SHA}'), {first} + number "
        f"FROM numbers({n_copies + 2})"
        for t in tables
    ]
    ch = _StatefulLocalCH(*(ddl(t) for t in tables), *inserts)
    scrubbed = await redaction.redact_versions(
        _KEY,
        _MID,
        first,
        when=datetime(2026, 1, 1),
        reason_blob="leak|admin",
        head=None,
        profiles=[],
        ch=ch,
    )
    assert scrubbed == [first + n for n in range(1, 1 + n_copies)]
    assert max(len(b.encode()) for b in ch.bound) <= ch_params.FIELD_BYTES
    rows = await ch.query_all("SELECT version, value FROM loom.memory_versions ORDER BY version")
    assert [r["value"] for r in rows] == [redaction.REDACTED_VALUE] * (1 + n_copies) + [
        "other text"
    ]
    for table in tables:
        assert SECRET not in str(await ch.query_all(f"SELECT value FROM loom.{table}")), table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_traces_of_thousands_of_copies_are_one_read() -> None:
    """A redaction reads the source traces of its copies, where a correction's published row
    names its plan item. Under ClickHouse alone the copies of a key with 7,000 of them are
    one sequentially consistent read of their range, which leaves out the named version, the
    version after them and the rows of other keys. Fails when each copy is read on its
    own."""
    from server.core.ch import sequential_reads_active
    from server.memory.store import history
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    class _Reads(_StatefulLocalCH):
        def __init__(self, *setup: str) -> None:
            super().__init__(*setup)
            self.reads: list[bool] = []

        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            self.reads.append(sequential_reads_active())
            return await super().query_all(sql, params)

    org, namespace, agent, user_id, session_id, key = _KEY
    first, n_copies = 1_700_000_000_000_000_000, 7000
    # The named version, its copies (one published by a correction), the version after them,
    # and the same versions of another key.
    traces = {
        key: f"multiIf(number = 0, 'named', number = 5000, 'correction:cor-1:a', "
        f"number > {n_copies}, 'after', '')",
        "another key": "'another key'",
    }
    inserts = [
        f"INSERT INTO loom.{t} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, source_trace) SELECT "
        f"'{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{k}', 'semantic', "
        f"'{SECRET}', '{_MID}', '{_TEXT_SHA}', {first} + number, {trace} "
        f"FROM numbers({n_copies + 2})"
        for t in ("memory", "memory_versions")
        for k, trace in traces.items()
    ]
    ch = _Reads(ddl("memory"), ddl("memory_versions"), *inserts)
    read = await history.copy_traces(_KEY, _MID, first + 1, first + n_copies, ch=ch)
    assert read == {"", "correction:cor-1:a"}
    assert ch.reads == [True]


async def test_under_the_authority_the_copies_traces_are_read_from_both_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a copy not yet delivered to ClickHouse is in the journal, and one past
    the journal's horizon only in ClickHouse: the traces of both, each one read of the
    copies' range, the journal's binding its two ends and ClickHouse's not sequential, as
    `find_history_target` reads a version there."""
    from server.core import pg
    from server.core.ch import sequential_reads_active
    from server.memory.store import history

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [{"source_trace": "correction:cor-1:a"}, {"source_trace": None}]

    class _CH:
        def __init__(self) -> None:
            self.reads: list[tuple[bool, dict[str, Any]]] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.reads.append((sequential_reads_active(), params))
            return [{"source_trace": "delivered"}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _CH()
    traces = await history.copy_traces(_KEY, _MID, 11, 7010, ch=ch)
    assert traces == {"correction:cor-1:a", "", "delivered"}
    [(sql, args)], [(sequential, params)] = sent, ch.reads
    assert "version BETWEEN $8 AND $9" in sql and args[-2:] == (11, 7010)
    assert not sequential and (params["first"], params["last"]) == (11, 7010)


async def test_a_redaction_of_thousands_of_copies_reads_their_traces_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The draft scrub after a redaction reads the source traces of its 7,000 copies in one
    call over their range, and a copy a correction published blanks the plan item. Fails
    when each copy is read on its own (7,000 round trips inside the op's timeout)."""
    import server.memory.store as memory_repo
    from server.knowledge.app import corrections
    from server.memory.app import definition_review

    org, namespace, agent, user_id, session_id, key = _KEY
    target = SimpleNamespace(
        memory_id=_MID,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=key,
        source_trace="",
        content_sha256=_TEXT_SHA,
        tags=(),
    )
    reads: list[tuple[Any, ...]] = []
    blanked: list[tuple[Any, ...]] = []

    async def copy_traces(*args: Any) -> set[str]:
        reads.append(args)
        return {"", "correction:cor-1:a"}

    async def one_copy(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a copy read on its own")

    async def redact_item(*args: Any) -> None:
        blanked.append(args)

    monkeypatch.setattr(memory_repo, "copy_traces", copy_traces)
    monkeypatch.setattr(memory_repo, "find_history_target", one_copy)
    monkeypatch.setattr(corrections, "redact_item", redact_item)
    copies = list(range(2, 7002))
    await definition_review.redact_candidates(org, target, None, copies)
    assert reads == [(_KEY, _MID, 2, 7001)]
    assert blanked == [(org, namespace, "cor-1", "a", _TEXT_SHA)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("over", "reached"),
    [(1, True), (2, True), (9, False)],
    ids=["over the version", "over a copy", "over another version"],
)
async def test_a_carried_tombstone_is_scrubbed_past_other_text(over: int, reached: bool) -> None:
    """`loom restore-carry apply` names the head each of its tombstones was written over in
    the tombstone's trace. One over the redacted version, or over a copy scrubbed with it,
    holds that text past a version of other text, where the copies its text names stop,
    under the placeholder hash here, which names no text: any redaction of the version
    scrubs it with them, `memory.redact` after the apply too. One over a version the
    redaction does not reach keeps its value, and so does a row that is no tombstone,
    whose trace a build before the marker was reserved let a caller write. Fails when the
    trace is not read, or reaches a version the text does not."""
    from server.memory.domain.delete_marks import Removed, restore_carry_trace
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    org, namespace, agent, user_id, session_id, key = _KEY
    trace = restore_carry_trace(
        "2026-01-02T00:00:00+00:00", 8, None, over, {"semantic": Removed(8, _CARRIED_AT)}
    )
    tables = ("memory", "memory_versions")
    tombstone = [
        f"INSERT INTO loom.{t} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, tombstoned_at, source_trace) "
        f"VALUES ('{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}', "
        f"'semantic', '{SECRET}', '{_MID}', '0', 7, toDateTime(1700000000), '{trace}')"
        for t in tables
    ]
    written = restore_carry_trace(
        "2026-01-02T00:00:00+00:00", 8, None, 1, {"semantic": Removed(8, _CARRIED_AT)}
    )
    tombstone += [
        f"INSERT INTO loom.{t} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, source_trace) "
        f"VALUES ('{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}', "
        f"'semantic', '{SECRET}', '{_MID}', '0', 8, '{written}')"
        for t in tables
    ]
    ch = _StatefulLocalCH(
        *(ddl(t) for t in tables), *(row for t in tables for row in _version_rows(t)), *tombstone
    )
    copies = await redaction.redact_versions(
        _KEY,
        _MID,
        1,
        when=datetime(2026, 1, 1),
        reason_blob="again|admin",
        head=None,
        profiles=[],
        ch=ch,
    )
    assert copies == ([2, 3, 4, 7] if reached else [2, 3, 4])
    for table in tables:
        rows = await ch.query_all(f"SELECT value FROM loom.{table} WHERE version = 7")
        assert (rows[0]["value"] == SECRET) is not reached, table
        rows = await ch.query_all(f"SELECT value FROM loom.{table} WHERE version = 8")
        assert rows[0]["value"] == SECRET, table


@pytest.mark.parametrize("head_live", [True, False])
async def test_derived_rows_are_purged_except_the_live_heads(head_live: bool) -> None:
    live = {"embeddings": ["the current value"], "chunks": [b"a" * 64]}
    ch = _StubCH(live)
    scrubs = await mr.key_derivative_scrubs(
        "acme",
        "shop",
        "a",
        "-",
        "-",
        "customer",
        head_live=head_live,
        through=2**63,
        ch=ch,
        set_chunks_kept=None,
    )
    counts = await mr.run_scrubs(scrubs, apply=True, ch=ch)
    assert counts == {
        "loom.memory_embeddings": 1,
        "loom.memory_chunks": 1,
        "loom.memory_code_links": 1,
    }
    emb_sql, emb_params = ch.statements[0]
    purge_sql, purge_params = ch.statements[1]
    chunk_sql, chunk_params = ch.statements[2]
    chunk_purge_sql, chunk_purge_params = ch.statements[3]
    links_sql, _ = ch.statements[4]
    # The embeddings delete asks the memory vector index to drop the deleted rows' copies,
    # and the chunks delete the memory chunk index.
    assert purge_sql == index_state.sql(MEMORY_INDEX).write_purge
    assert (purge_params["org"], purge_params["ns"]) == ("acme", "shop")
    assert chunk_purge_sql == index_state.sql(MEMORY_CHUNK_INDEX).write_purge
    assert (chunk_purge_params["org"], chunk_purge_params["ns"]) == ("acme", "shop")
    # the suggestions deleted links kept; the live head's links are its own
    assert links_sql.startswith("ALTER TABLE loom.memory_code_links UPDATE suggestion = ''")
    # every row not made from the live head's value: superseded, deleted, not relinked yet
    assert "inputs_hash != {live:String}" in links_sql and "memory_key = {k:String}" in links_sql
    assert "tombstoned_at" not in links_sql
    # Deleted, never UPDATEd: an update of the vector table leaves patch parts.
    assert emb_sql.startswith("DELETE FROM loom.memory_embeddings")
    assert chunk_sql.startswith("DELETE FROM loom.memory_chunks")
    assert "memory_key = {k:String}" in emb_sql and "NOT IN {live:Array(String)}" in emb_sql
    assert "parent_memory_key = {k:String}" in chunk_sql
    assert "NOT IN {live:Array(FixedString(64))}" in chunk_sql
    if head_live:
        assert emb_params["live"] == ["the current value"]
        assert chunk_params["live"] == ["a" * 64]
    else:
        assert emb_params["live"] == [] and chunk_params["live"] == []


async def test_nothing_is_rewritten_where_no_row_holds_text() -> None:
    class _Empty(_StubCH):
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"n": 0}

    ch = _Empty()
    scrubs = await mr.key_derivative_scrubs(
        "acme",
        "shop",
        "a",
        "-",
        "-",
        "customer",
        head_live=False,
        through=2**63,
        ch=ch,
        set_chunks_kept=None,
    )
    assert await mr.run_scrubs(scrubs, apply=True, ch=ch) == {
        "loom.memory_embeddings": 0,
        "loom.memory_chunks": 0,
        "loom.memory_code_links": 0,
    }
    assert ch.statements == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_search_row_purge_judges_by_real_hash_version_bound_and_fence() -> None:
    """A row without a real hash (none, the placeholder '0', NUL-padded or not, or one not
    in lowercase hex) is judged by its excerpt, also past the redaction's version bound,
    so the live head's text keeps its row. A real hash is judged by itself: a row stamped
    after the bound is a newer write's, unless it carries the redacted text. A fence
    stays."""
    live_sha, old_sha, redacted_sha = "a" * 64, "b" * 64, "c" * 64
    ch = _StubCH({"embeddings": ["the current value"]})
    scrubs = await mr.key_derivative_scrubs(
        "acme",
        "shop",
        "a",
        "-",
        "-",
        "customer",
        head_live=True,
        through=10,
        live_sha=live_sha,
        redacted_sha=redacted_sha,
        ch=ch,
        set_chunks_kept=None,
    )
    await mr.run_scrubs(scrubs, apply=True, ch=ch)
    emb_sql, emb_params = ch.statements[0]
    rows = [
        ("0", "the current value", 1, 1),
        ("0", "the current value", 20, 1),
        ("0", "an older value", 1, 1),
        ("0", "an older value", 20, 1),
        ("", "a pre-hash value", 20, 1),
        ("0" + "\\0" * 63, "a padded placeholder", 20, 1),
        ("A" * 64, "an uppercase digest", 20, 1),
        (live_sha, "the current value", 1, 1),
        (old_sha, "an older value", 1, 1),
        (old_sha, "a newer write", 20, 1),
        (redacted_sha, "the redacted value", 20, 1),
        ("", "", 1, 0),  # a fence: no text
    ]
    values = ", ".join(f"('{h}', '{t}', {v}, {d})" for h, t, v, d in rows)
    # The columns the purge reads, typed as loom.memory_embeddings has them (its own DDL
    # needs a full-width vector on every row).
    setup = [
        "CREATE TABLE loom.memory_embeddings (org String, namespace String, agent String, "
        "user_id String, session_id String, memory_key String, content_sha256 String, "
        "content_excerpt String, version UInt64, embedding_dim UInt16, "
        "entities Array(LowCardinality(String)), concepts Array(String)) ENGINE = Memory",
        "INSERT INTO loom.memory_embeddings SELECT 'acme', 'shop', 'a', '-', '-', 'customer', "
        f"h, t, v, d, [], [] FROM values('h String, t String, v UInt64, d UInt16', {values})",
    ]
    where = emb_sql.split("\nWHERE ", 1)[1].split("\nSETTINGS", 1)[0]
    purged = run(
        setup,
        "SELECT content_sha256 AS h, content_excerpt AS t, version AS v "
        f"FROM loom.memory_embeddings WHERE {where}",
        emb_params,
    )
    assert sorted((r["t"], int(r["v"])) for r in purged) == [
        ("a padded placeholder", 20),
        ("a pre-hash value", 20),
        ("an older value", 1),
        ("an older value", 1),
        ("an older value", 20),
        ("an uppercase digest", 20),
        ("the redacted value", 20),
    ]


def test_the_record_purge_reaches_every_table_that_holds_a_record() -> None:
    """A table with a record id column holds a kind record's fields or a copy of
    them. Each one is purged, by a lightweight delete bounded by org and namespace: a
    record table added without its purge fails here."""
    from tests.unit.schema_ddl import columns, tables

    # The governance outbox's record_id names a governance record, not a kind record. A
    # lineage edge's record_ids name the decision versions it supports, and its quotes are
    # the source document's words, not a record's fields. A re-derivation names the version
    # to state again and its sources, none of its text; one whose version is gone ends
    # `purged` with nothing restated (`decision_rederive._rederive`).
    named_only = {"governance_outbox", "decision_sources", "decision_rederivations"}
    holding = {
        f"loom.{t}"
        for t in tables()
        if any("record_id" in c for c in columns(t)) and t not in named_only
    }
    scrubs = redaction.kind_record_scrubs("acme", "shop", "customer", [_MID], ["decision"])
    assert {s.table for s in scrubs} == holding
    assert len(scrubs) == len(holding) == 5
    for s in scrubs:
        assert s.update == f"DELETE FROM {s.table}"
        assert s.where.startswith("org = {org:String} AND namespace = {ns:String} ")
        assert s.update_sql().endswith("SETTINGS lightweight_deletes_sync = 2")


def test_every_scrub_writes_the_one_placeholder() -> None:
    """The scrubs spell the placeholder per statement (the mutation inventory reads each
    rewrite whole); they all write the module's constant, and the authority's seals it."""
    from server.memory.domain.sealed_memory import SCRUBBED

    for sql in (redaction._MEMORY_SCRUB, redaction._VERSIONS_SCRUB, redaction._SHARED_SCRUB):
        assert f"'{redaction.REDACTED_VALUE}'" in sql
    assert SCRUBBED["value"] == redaction.REDACTED_VALUE


def test_the_authoritys_scrub_clears_the_columns_clickhouse_clears() -> None:
    """Under Postgres a redaction rewrites the heads and the journal (`pg_memory._SCRUBBED`):
    it stores, sealed, the cleared value the ClickHouse scrub writes to each of its columns
    (`sealed_memory.SCRUBBED`), and records when and why."""
    from server.memory.domain.sealed_memory import SCRUBBED
    from server.memory.store import pg_memory

    cleared = {
        col: _literal(v)
        for col, v in _assignments(redaction._MEMORY_SCRUB).items()
        if col != "tags"
    }
    assert SCRUBBED == cleared
    assert cleared["rejection_reason"] == ""
    # The tags keep all but the set-aside note, in both stores.
    assert "'tags', coalesce(" in pg_memory._SCRUBBED
    assert "WHERE NOT starts_with(t.tag, 'set-aside-note:')" in pg_memory._SCRUBBED
    # Last, so no cleared value overwrites them. The reason is the call's, or the stored
    # one on a row whose stored reason starts with an expiry's marker, each rewrite judging
    # the row it rewrites.
    assert pg_memory._SCRUBBED.endswith(
        "'redacted_at', $10::text, 'redaction_reason', CASE WHEN starts_with("
        "row->>'redaction_reason', 'expired:anonymize') THEN row->>'redaction_reason' "
        "ELSE $11::text END)"
    )
    assert (
        "CASE WHEN starts_with((payload->'row')->>'redaction_reason', 'expired:anonymize') "
        "THEN (payload->'row')->>'redaction_reason' ELSE $11::text END)"
    ) in pg_memory._SCRUBBED_PAYLOAD


_TAGS = ["perf", "set-aside:other", "set-aside-on:2026-12-15", "set-aside-note:ssn 078-05-1120"]
_KEPT = ["perf", "set-aside:other", "set-aside-on:2026-12-15"]


def test_both_version_scrubs_drop_the_set_aside_note() -> None:
    """A set-aside note is free text a person gave: each version a redaction rewrites drops
    its `set-aside-note:` tag and keeps every other tag, in order."""
    for sql in (redaction._MEMORY_SCRUB, redaction._VERSIONS_SCRUB):
        assert _assignments(sql)["tags"] == (
            "arrayFilter(t -> NOT startsWith(t, 'set-aside-note:'), tags)"
        )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_scrubs_tag_filter_keeps_every_other_tag() -> None:
    kept = _assignments(redaction._MEMORY_SCRUB)["tags"]
    rows = run([], f"SELECT {kept} AS kept FROM (SELECT {_TAGS!r} AS tags)")
    assert rows == [{"kept": _KEPT}]


def test_a_version_served_from_clickhouse_drops_the_set_aside_note() -> None:
    from server.memory.store import pg_memory
    from tests.unit.memory_rows import memory_head

    out = pg_memory._scrubbed(
        memory_head(org="o", namespace="n", tags=_TAGS),
        {"redacted_at": datetime(2026, 2, 1, tzinfo=UTC), "redaction_reason": "leak"},
    )
    assert out.tags == _KEPT


@pytest.mark.parametrize(
    ("stored", "left"),
    [
        ("expired:anonymize", "expired:anonymize"),
        ("expired:anonymize|retention", "expired:anonymize|retention"),
        ("", "leak|admin"),
        ("first|admin", "leak|admin"),
    ],
    ids=["marker", "marker-with-reason", "unredacted", "redacted-before"],
)
def test_a_version_served_from_clickhouse_keeps_an_expirys_reason(stored: str, left: str) -> None:
    """A copy whose own reason starts with the expiry's marker keeps that reason whole, as
    the authority's rows of such a version do; any other copy takes the reason of its
    `memory_redactions` row."""
    from server.memory.store import pg_memory
    from tests.unit.memory_rows import memory_head

    out = pg_memory._scrubbed(
        memory_head(org="o", namespace="n", redaction_reason=stored),
        {"redacted_at": datetime(2026, 2, 1, tzinfo=UTC), "redaction_reason": "leak|admin"},
    )
    assert out.redaction_reason == left


def test_both_stores_stamp_the_same_versions_under_the_authority() -> None:
    """A copy or a profile version redacted with its rejection reason left is scrubbed
    again in ClickHouse. No row of the authority holds such a reason, as the boot cleared
    it when it sealed them (`sealed_memory.seal_stored`): its heads and journal rewrite the
    copies and profile versions not redacted yet and those whose stored reason starts with
    an expiry's marker, and under the authority ClickHouse stamps only those and the named
    version, so both keep the first time and reason of a redacted copy without the marker.
    The lease lookup of a retry reads every redacted row."""
    from server.memory.store import pg_memory

    assert redaction._REDACTED_ROWS.count(redaction._UNSCRUBBED) == 2
    for where, row in (
        (pg_memory._REDACTED_HEADS, "row"),
        (pg_memory._REDACTED_PAYLOADS, "(payload->'row')"),
    ):
        chosen = (
            f"({row}->>'redacted_at' IS NULL "
            f"OR starts_with({row}->>'redaction_reason', 'expired:anonymize'))"
        )
        # The later copies on the key, then the profile versions built from the memory.
        assert f"(version = ANY($9::bigint[]) AND {chosen})" in where, where
        assert where.endswith(f" AND {chosen}))"), where
        assert where.count(" IS NULL") == where.count(chosen) == 2, where
    every = (pg_memory._REDACTED_HEADS, pg_memory._REDACTED_PAYLOADS, pg_memory._REDACTED_EVER)
    for where in every:
        assert "rejection_reason" not in where
    for stamp in ("redacted_at", "redaction_reason"):
        assert stamp not in pg_memory._REDACTED_EVER
    stamped = f"if({redaction._STAMPS_ANEW}, "
    assert redaction._MARK_FIRST_REDACTED.count(stamped) == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_under_the_authority_a_redacted_copy_keeps_its_first_time_and_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the authority's rows of a copy an earlier redaction left its reason
    on hold no reason (the boot cleared it), so the authority does not stamp them again:
    ClickHouse clears the reason it holds and keeps the copy's first time and reason, as
    the authority does. The named version and an unredacted copy take this call's. Fails
    when the two stores answer a different redaction for one version."""
    from server.core import pg
    from server.memory.store import pg_memory
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    async def authority_redact(*_a: Any, **_k: Any) -> tuple[list[Any], list[int]]:
        return [], [2, 3, 4]

    async def no_wait(*_a: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "wait_out", no_wait)
    monkeypatch.setattr(pg_memory, "redact", authority_redact)
    tables = ("memory", "memory_versions")
    ch = _StatefulLocalCH(
        *(ddl(t) for t in tables), *(row for t in tables for row in _version_rows(t))
    )
    await redaction.redact_versions(
        _KEY,
        _MID,
        1,
        when=datetime(2026, 1, 1),
        reason_blob="again|admin",
        head=None,
        profiles=[],
        ch=ch,
    )
    for table in tables:
        rows = await ch.query_all(
            "SELECT version, rejection_reason, redaction_reason, toUnixTimestamp(redacted_at) "
            f"AS at FROM loom.{table} ORDER BY version"
        )
        stored = {int(r["version"]): r for r in rows}
        assert {v: r["rejection_reason"] for v, r in stored.items() if v != 5} == {
            1: "",
            2: "",
            3: "",
            4: "",
            _PROFILE_VERSION: "",
        }, table
        # The first redaction's time is 1700000000; this call's is in 2026.
        stamps = {
            v: (int(r["at"]) == 1700000000, r["redaction_reason"])
            for v, r in stored.items()
            if v != 5
        }
        first, again = (True, "first|admin"), (False, "again|admin")
        assert stamps == {1: again, 2: again, 3: first, 4: first, _PROFILE_VERSION: first}, table


def test_a_version_served_from_clickhouse_past_the_journal_is_scrubbed_alike() -> None:
    """A redacted version the journal no longer holds serves ClickHouse's copy scrubbed by
    its redaction row (`pg_memory._scrubbed`): every column the authority's scrub clears
    is cleared there too, so a column added to one scrub and not the other fails here."""
    from server.memory.domain.sealed_memory import SCRUBBED
    from server.memory.store import pg_memory
    from tests.unit.memory_rows import memory_head

    # Every column the scrub clears holds the secret, whatever its type.
    text = {
        col: ["hunter2"]
        if isinstance(v, list)
        else '{"text": "hunter2"}'
        if col == "value"
        else "hunter2"
        for col, v in SCRUBBED.items()
    }
    copy = memory_head(org="o", namespace="n", **text)
    redacted_at = datetime(2026, 2, 1, 0, 0, 0, 250_000, tzinfo=UTC)
    out = pg_memory._scrubbed(
        copy, {"redacted_at": redacted_at, "redaction_reason": "leak"}
    ).model_dump()
    # As the authority's scrub stamps it: naive UTC, to the second.
    assert out["redacted_at"] == datetime(2026, 2, 1)
    for col in SCRUBBED:
        assert "hunter2" not in str(out[col]), col
    assert out["value_text"] == redaction.REDACTED_VALUE
    assert out["redaction_reason"] == "leak"
