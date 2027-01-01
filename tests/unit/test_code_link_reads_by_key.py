"""The reads behind a code read's lessons narrow by the sort key, and still judge each row
by its newest version: a link moved away, a link moved in, a deleted link and a memory id
a restore replaced read as they do under FINAL alone. Real SQL on clickhouse-local, with
merges stopped so every version stays in its own part.

Under the Postgres authority the memory heads these reads judge are the authority's: a
read of heads at identities sends ClickHouse no statement, and a report of a namespace
keeps a row ClickHouse read only while the authority serves its key's head at the version
read."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.core import pg, request_work
from server.core.ch_params import fits
from server.core.naming import shadow_of
from server.core.seal import SEALED
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.domain.record_kinds import SET_ASIDE_NOTE
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import code_links, code_plane_reads, pg_memory
from tests.unit import clickhouse_local
from tests.unit.memory_rows import CONTENT_KEY, projection_row, sealed
from tests.unit.test_event_refs_store import _primary_keys
from tests.unit.test_event_refs_store import _Recording as _Statements

pytestmark = [
    pytest.mark.skipif(
        clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
    ),
    pytest.mark.asyncio,
]

P = "src/a.py"
ID = {name: f"00000000-0000-0000-0000-00000000000{n}" for n, name in enumerate("abcdefg", 1)}


def _link(
    name: str,
    version: int,
    *,
    path: str = "src/z.py",
    anchored: str = "",
    former: str = "",
    gone: bool = False,
) -> str:
    former_rows = f"[('{former}', 'f', '', '', '', '')]" if former else "[]"
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, state, anchored_path, former, "
        "tombstoned_at, version) VALUES ('o', 'c', "
        f"'{path}', 'f', 'n', '{ID[name]}', 'k-{name}', 'a', 'fresh', '{anchored}', "
        f"{former_rows}, {'now()' if gone else 'NULL'}, {version})"
    )


class _Recording:
    """A client that keeps each statement's text and returns no rows."""

    def __init__(self, reads: list[str]) -> None:
        self.reads = reads

    async def query_all(self, sql: str, params: object = None) -> list:
        self.reads.append(sql)
        return []


def _links_ch(*rows: str) -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory_code_links"),
        "SYSTEM STOP MERGES loom.memory_code_links",
        *rows,
    )


async def test_a_link_is_found_by_its_anchor_or_former_path_as_its_newest_version_has_it() -> None:
    ch = _links_ch(
        _link("a", 1, anchored=P),
        _link("a", 2, anchored="src/b.py"),  # moved away: not here
        _link("b", 1, anchored="src/b.py"),
        _link("b", 2, anchored=P),  # moved in
        _link("c", 1, anchored=P),
        _link("c", 2, anchored=P, gone=True),  # deleted
        _link("d", 1, anchored=P),  # here all along
        _link("e", 1, former=P),
        _link("e", 2),  # its former path dropped
        _link("f", 1, former=P),  # moved from here
        _link("g", 1, path=P),  # on the path itself
    )
    got = await code_links.for_paths("o", ["c"], [P], include_former=True, namespaces=["n"], ch=ch)
    assert sorted(r["memory_key"] for r in got) == ["k-b", "k-d", "k-f", "k-g"]
    assert {r["memory_key"]: r["version"] for r in got}["k-b"] == 2


async def test_the_reads_off_the_sort_key_take_their_keys_from_the_index_first() -> None:
    reads: list[str] = []
    await code_links.for_paths("o", ["c"], [P], include_former=True, ch=_Recording(reads))
    by_key = f"({code_links._KEY}) IN (SELECT {code_links._KEY} FROM loom.memory_code_links WHERE"
    column = {
        sql: next(c for c in ("anchored_path", "former.path", "path") if c in sql.split(by_key)[0])
        for sql in reads
    }
    # path is in the sort key: FINAL narrows by it alone
    assert {column[sql]: by_key in sql for sql in reads} == {
        "anchored_path": True,
        "former.path": True,
        "path": False,
    }


async def test_a_memorys_links_are_read_as_their_newest_versions_have_them() -> None:
    ch = _links_ch(
        _link("a", 1),  # live
        _link("b", 1),
        _link("b", 2, gone=True),  # deleted
        _link("c", 1, gone=True),
        _link("c", 2),  # written again
        _link("d", 1),  # another memory
    )
    ids = [ID[n] for n in "abc"]
    assert sorted(r["memory_key"] for r in await code_links.for_memories("o", ids, ch=ch)) == [
        "k-a",
        "k-c",
    ]
    states = await code_links.link_states("o", ["n"], ids, ch=ch)
    assert sorted(r["mid"] for r in states) == [ID["a"], ID["c"]]
    ch.setup += [clickhouse_local.ddl("memory"), *(_head_row(f"k-{n}", ID[n]) for n in "abcd")]
    idents = [("n", "a", "-", "-", f"k-{n}") for n in "abc"] + [("other", "a", "-", "-", "k-d")]
    got = await code_links.live_links("o", idents, ch=ch)
    # k-d is another namespace's identity: its key is in the list, its link is not served
    assert sorted((r["memory_key"], r["version"]) for r in got) == [("k-a", 1), ("k-c", 2)]


def _head_row(
    key: str, mid: str, *, namespace: str = "n", gone: bool = False, version: int = 1
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, status, tombstoned_at, version) VALUES ('o', '{namespace}', 'a', "
        f"'-', '-', '{key}', '{mid}', 'text', 'active', {'now()' if gone else 'NULL'}, "
        f"{version})"
    )


def _link_of(namespace: str, key: str, mid: str) -> str:
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        f"namespace, memory_id, memory_key, agent, state, version) VALUES ('o', 'c', 'src/z.py', "
        f"'f', '{namespace}', '{mid}', '{key}', 'a', 'fresh', 1)"
    )


async def test_the_links_at_identities_are_those_of_the_memories_served_there() -> None:
    """Asked for the identities of `k` and of a deleted memory in `n`, the read answers the
    link of the memory served at `k` alone: not the link of the memory id a restore
    replaced at that identity, whose older version stays in a part of its own, nor the link
    of another namespace's memory under the same key, nor the deleted memory's."""
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("memory_code_links"),
        "SYSTEM STOP MERGES",
        _head_row("k", ID["d"]),
        _head_row("k", ID["a"], version=2),  # a restore put ID a under the identity
        _head_row("k", ID["b"], namespace="other"),
        _head_row("gone", ID["c"], gone=True),
        _link_of("n", "k", ID["a"]),
        _link_of("n", "k", ID["d"]),
        _link_of("other", "k", ID["b"]),
        _link_of("n", "gone", ID["c"]),
    )
    idents = [("n", "a", "-", "-", "k"), ("n", "a", "-", "-", "gone")]
    got = await code_links.live_links("o", idents, ch=ch)
    assert [(r["namespace"], r["memory_key"], r["memory_id"]) for r in got] == [("n", "k", ID["a"])]


async def test_under_postgres_the_links_are_those_of_the_heads_the_authority_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the link read under the Postgres authority reads loom.memory in
    ClickHouse (the store here holds no such table) or asks for more than the links of
    the ids the authority serves at the identities, under the scope of their targets,
    with the request's store figures held back first: the link of the id a restore
    replaced and of another namespace's memory under the same key are not answered, and
    with no served head ClickHouse is not asked."""
    asked: list[tuple[str, list[tuple[str, ...]], tuple[str, ...] | None]] = []
    order: list[str] = []
    served = [ID["a"]]

    async def served_ids_at(org: str, idents: list[tuple[str, ...]], label: object) -> list[str]:
        asked.append((org, list(idents), label.targets))  # type: ignore[attr-defined]
        order.append("ids")
        return served

    async def withhold(org: str, label: object) -> None:
        order.append("figures held")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "served_ids_at", served_ids_at)
    monkeypatch.setattr(request_work, "withhold_store_parts_under", withhold)
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory_code_links"),
        _link_of("n", "k", ID["a"]),
        _link_of("n", "k", ID["d"]),
        _link_of("other", "k", ID["b"]),
        _link_of("n", "gone", ID["c"]),
    )
    idents = [("n", "a", "-", "-", "k"), ("n", "a", "-", "-", "gone")]
    got = await code_links.live_links("o", idents, ch=ch)
    assert [(r["namespace"], r["memory_key"], r["memory_id"]) for r in got] == [("n", "k", ID["a"])]
    assert asked == [("o", sorted(idents), ("n",))]
    assert order == ["figures held", "ids"]
    reads: list[str] = []
    await code_links.live_links("o", idents, ch=_Recording(reads))
    by_key = f"({code_links._KEY}) IN (SELECT {code_links._KEY} FROM loom.memory_code_links WHERE"
    assert [sql.split(by_key)[1].strip() for sql in reads] == [
        "org = {org:String} AND memory_id IN {mids:Array(UUID)})"
    ]
    served.clear()
    assert await code_links.live_links("o", idents, ch=_Recording(reads)) == []
    assert len(reads) == 1


class _Unread:
    """A ClickHouse client that refuses every statement."""

    async def query_all(self, sql: str, params: object = None) -> list:
        raise AssertionError(sql)


async def test_under_postgres_the_served_heads_are_the_authority_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the heads of the linked hits under the Postgres authority are read from
    loom.memory in ClickHouse (the client here refuses every statement), outside the read
    scope or the scope of their targets, before the request's store figures are held back,
    or in other columns than the ClickHouse read answers."""
    asked: list[tuple[object, ...]] = []
    order: list[str] = []
    head = {c: None for c in code_links._HEAD_FIELDS} | {
        "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-", "memory_key": "k",
        "memory_id": ID["a"], "content_sha256": "ab", "status": "active", "value": "text",
        "tags": ["repo:x"], "files": ["src/a.py"],
    }  # fmt: skip

    async def served_heads_at(
        org: str, idents: list[tuple[str, ...]], *, label: object, scope: ReadFilters
    ) -> list[dict[str, object]]:
        asked.append((org, list(idents), label.targets, scope))  # type: ignore[attr-defined]
        order.append("heads")
        return [head]

    async def withhold(org: str, label: object) -> None:
        order.append("figures held")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "served_heads_at", served_heads_at)
    monkeypatch.setattr(request_work, "withhold_store_parts_under", withhold)
    scope = ReadFilters(scope="own_user", user_id="-", session_id=None)
    idents = [("n", "a", "-", "-", "k"), ("n", "a", "-", "-", "k")]
    (got,) = await code_links.served_heads("o", idents, scope=scope, ch=_Unread())  # type: ignore[arg-type]
    assert tuple(got) == code_links._SERVED_FIELDS
    assert (got["mid"], got["sha"], got["tags"], got["files"]) == (
        ID["a"], "ab", ["repo:x"], ["src/a.py"],
    )  # fmt: skip
    assert asked == [("o", [idents[0]], ("n",), scope)]
    assert order == ["figures held", "heads"]


async def test_under_postgres_a_stored_head_reads_as_the_clickhouse_row_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head as the authority stores it (sparse, its typed columns beside it, its content
    sealed) answers each column of the ClickHouse read with the value of the row ClickHouse
    holds of it, read without its ciphertext. Fails when a column the hits' code state
    judges differs by the authority, or when the read needs the head's content key."""
    row = projection_row(
        org="o", namespace="n", agent="a", memory_key="k", memory_id=ID["a"], value="text",
        tags=["repo:x"], files=["src/a.py"], pinned=1, lock_mode="hard",
        lock_until=datetime(2031, 1, 1), verified_by="human:x", verified_at=datetime(2030, 1, 1),
    )  # fmt: skip
    del row["value_text"]
    stored = sealed(pg_memory.slim_row(pg_memory.encode_row(row)))
    del stored[SEALED]
    sent: list[str] = []

    async def fetch(sql: str, *args: object) -> list[dict[str, object]]:
        sent.append(sql)
        return [{**{c: row[c] for c in TYPED_HEAD_FIELDS}, "row": stored}]

    async def withhold(org: str, label: object) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(request_work, "withhold_store_parts_under", withhold)
    ident = ("n", "a", "-", "-", "k")
    (got,) = await code_links.served_heads("o", [ident], scope=WHOLE_NAMESPACE, ch=_Unread())  # type: ignore[arg-type]
    held = {c: row[c] for c in code_links._SERVED_FIELDS if c not in ("mid", "sha")}
    assert got == held | {"mid": ID["a"], "sha": str(row["content_sha256"])}
    (sql,) = sent
    assert f"c.row - '{SEALED}' AS row" in sql and "content_key" not in sql


def test_the_postgres_served_fields_are_the_columns_the_clickhouse_read_selects() -> None:
    """Fails when the ClickHouse statement gains or loses a column the Postgres head is
    not cut to: the two modes then answer different heads to the same hit."""
    select = code_links._SERVED_HEADS.split("FROM")[0].replace("SELECT", "")
    columns = [c.split(" AS ")[-1].strip() for c in select.split(",")]
    assert tuple(columns) == code_links._SERVED_FIELDS


class _Sent:
    """A ClickHouse client that keeps each statement's text and answers `rows`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: object = None, **_: object) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return [dict(r) for r in self.rows]


class _Authority:
    """Postgres holding live memory: it answers `rows` to every statement and keeps each
    with its arguments; `order` notes the hold of the request's store figures and each
    statement as they run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.order: list[str] = []
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetch", self.fetch)
        monkeypatch.setattr(request_work, "withhold_store_parts_under", self.withhold)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        self.order.append("authority")
        return self.rows

    async def withhold(self, org: str, label: object) -> None:
        self.order.append("figures held")


class _Heads(_Authority):
    """Postgres holding `rows` as its heads: of those that hold a memory id a statement
    binds, it answers the ones at the identities the statement joins (`_EXACT_KEYS`, bound
    first), and every one to a statement that joins no identity."""

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        await super().fetch(sql, *args)
        ids = {i for a in args if isinstance(a, list) for i in a if isinstance(i, UUID)}
        held = [h for h in self.rows if UUID(h["memory_id"]) in ids]
        if pg_memory._EXACT_KEYS not in sql:
            return held
        at = set(zip(*args[:6], strict=True))
        return [h for h in held if tuple(h[c] for c in code_links.IDENTITY) in at]


def _held(key: str, mid: str, *, agent: str = "a", **cols: Any) -> dict[str, Any]:
    """The row ClickHouse holds of a memory of `n` under `key` with the id `mid`, written
    by `agent`."""
    row = projection_row(
        org="o", namespace="n", agent=agent, memory_key=key, memory_id=mid, value="text",
        tags=["repo:x"], files=["src/a.py"], **cols,
    )  # fmt: skip
    del row["value_text"]
    return row


def _stored_head(row: dict[str, Any], *, opened: bool) -> dict[str, Any]:
    """`row` as a head read of the authority answers it: its typed columns beside the row
    it stores, sparse and sealed; with `opened` its content key too, else the row without
    its ciphertext."""
    stored = sealed(pg_memory.slim_row(pg_memory.encode_row(row)))
    typed = {c: row[c] for c in TYPED_HEAD_FIELDS}
    if opened:
        return typed | {"row": stored, "content_key": CONTENT_KEY}
    del stored[SEALED]
    return typed | {"row": stored}


async def test_under_postgres_the_heads_of_linked_memories_are_the_authority_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the heads of linked memories under the Postgres authority are read from
    loom.memory in ClickHouse, which holds each head as it was last published, or by more
    than one statement to the authority: at the identities, inside the read scope and the
    scope of their targets, a head of any status and a deleted one, each only while it
    holds the id asked for at its identity, after the request's store figures are held
    back."""
    gone = _held("k1", ID["a"], status="superseded", tombstoned_at=datetime(2031, 1, 1))
    other = _held("k2", ID["a"])  # the id asked for at k1, not the one asked for at k2
    authority = _Authority(monkeypatch, [_stored_head(r, opened=True) for r in (gone, other)])
    ch = _Sent()
    scope = ReadFilters(scope="own_user", user_id="-", session_id=None)
    linked = [_named("k1", ID["a"]), _named("k2", ID["b"]), _named("k1", ID["a"])]
    heads = await code_links.heads_by_identity("o", linked, scope=scope, ch=ch)  # type: ignore[arg-type]
    assert ch.sql == []
    assert [(h["memory_key"], h["mid"], h["status"], h["tombstoned_at"]) for h in heads] == [
        ("k1", ID["a"], "superseded", datetime(2031, 1, 1))
    ]
    assert authority.order == ["figures held", "authority"]
    ((sql, args),) = authority.sent
    assert args == (
        ["o", "o"], ["n", "n"], ["a", "a"], ["-", "-"], ["-", "-"], ["k1", "k2"],
        ["n"], "-", [UUID(ID["a"]), UUID(ID["b"])],
    )  # fmt: skip
    assert sql.split(pg_memory._EXACT_KEYS)[1].strip() == (
        "WHERE (namespace = ANY($7::text[])) AND user_id = $8 AND c.memory_id = ANY($9::uuid[])"
    )


async def test_under_postgres_a_stored_linked_head_reads_as_the_clickhouse_row_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head as the authority stores it (sparse, its typed columns beside it, its content
    sealed), opened with its content key, answers each column of the ClickHouse read with
    the value of the row ClickHouse holds of it. Fails when a column a lesson, an
    out-of-date mark or a session start's slot reads of a linked memory differs by the
    authority."""
    row = _held(
        "k", ID["a"], status="conflicted", pinned=1, lock_mode="hard",
        lock_until=datetime(2031, 1, 1), verified_by="human:x", verified_at=datetime(2030, 1, 1),
        confirmed_at=datetime(2030, 6, 1), sensitivity="medium", actor="sa:writer",
        valid_to=datetime(2032, 1, 1),
    )  # fmt: skip
    authority = _Authority(monkeypatch, [_stored_head(row, opened=True)])
    ch = _Sent()
    linked = [_named("k", ID["a"])]
    (got,) = await code_links.heads_by_identity("o", linked, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    assert ch.sql == []
    held = {c: row[c] for c in code_links._HEAD_FIELDS}
    assert got == held | {"mid": ID["a"], "sha": str(row["content_sha256"]), "status": "conflicted"}
    ((sql, _),) = authority.sent
    assert " AS content_key " in sql


def test_the_postgres_head_fields_are_the_columns_the_clickhouse_read_selects() -> None:
    """Fails when the ClickHouse statement of a linked memory's head gains or loses a
    column the Postgres head is not cut to: the two authorities then answer different
    heads of the same memory."""
    select = code_links._HEADS.split("FROM")[0].replace("SELECT", "")
    columns = {c.split(" AS ")[-1].strip() for c in select.split(",")}
    assert columns == {*code_links._HEAD_FIELDS, "mid", "sha", "status"}


async def test_under_postgres_a_linked_memory_and_its_copy_each_read_their_own_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy restored into its namespace under another agent keeps the memory's id, and
    each of the two rows holds links of its own. Fails when the head of a linked memory
    under the Postgres authority is read by its id and name alone, which answers the
    copy's head to a read of the original. Asked for both, the read answers each at the
    identity it is stored at."""
    own, copy = _held("k", ID["a"]), _held("k", ID["a"], agent="b", pinned=1)
    authority = _Heads(monkeypatch, [_stored_head(r, opened=True) for r in (copy, own)])
    original = _named("k", ID["a"])
    ch = _Sent()
    heads = await code_links.heads_by_identity("o", [original], scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    assert [(code_links.stored_at(h), h["pinned"]) for h in heads] == [(original, 0)]
    both = [original, original._replace(agent="b")]
    heads = await code_links.heads_by_identity("o", both, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    assert sorted((code_links.stored_at(h), h["pinned"]) for h in heads) == [
        (both[0], 0),
        (both[1], 1),
    ]
    assert ch.sql == [] and len(authority.sent) == 2


async def test_under_postgres_the_path_hint_heads_are_the_authority_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the heads of a path hint under the Postgres authority are read from
    loom.memory in ClickHouse, or from the authority with a head's ciphertext or content
    key, outside the scope of the candidates' targets, before the request's store figures
    are held back or past the hint's deadline: one statement for the served heads a file
    listing shows at the identities the candidates are stored at that hold a candidate's
    id, and no statement once the deadline has passed."""
    rows = [_stored_head(_held(f"k{n}", ID[c]), opened=False) for n, c in enumerate("ab")]
    authority = _Authority(monkeypatch, rows)
    ch = _Sent()
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    candidates = [_named("k0", ID["a"]), _named("k1", ID["b"])]
    heads = await code_links.path_hint_heads("o", candidates, until=time.monotonic() + 60)
    assert ch.sql == []
    assert [tuple(h) for h in heads] == [code_links._PATH_HINT_FIELDS] * 2
    assert [code_links.stored_at(h) for h in heads] == candidates
    assert authority.order == ["figures held", "authority"]
    ((sql, args),) = authority.sent
    assert f"c.row - '{SEALED}' AS row {pg_memory._EXACT_KEYS}" in sql
    assert "content_key" not in sql
    assert args == (
        ["o", "o"], ["n", "n"], ["a", "a"], ["-", "-"], ["-", "-"], ["k0", "k1"],
        ["active", "conflicted"], ["n"], [UUID(ID["a"]), UUID(ID["b"])],
    )  # fmt: skip
    assert sql.endswith(pg_memory._FILE_LISTING_VISIBLE)
    assert await code_links.path_hint_heads("o", candidates, until=time.monotonic() - 1) == []
    assert len(authority.sent) == 1 and ch.sql == []


async def test_under_postgres_a_path_hint_reads_its_candidate_s_head_and_no_copy_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy restored into its namespace under another agent keeps the memory's id, and
    the hint's candidate is the original's row alone. Fails when the heads read under the
    Postgres authority is not by the identity the candidate is stored at: the copy's head
    answers beside the original's, or the statement reads it to drop it afterwards."""
    own, copy = _held("k", ID["a"]), _held("k", ID["a"], agent="b")
    authority = _Heads(monkeypatch, [_stored_head(r, opened=False) for r in (copy, own)])
    ch = _Sent()
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    candidate = _named("k", ID["a"])
    heads = await code_links.path_hint_heads("o", [candidate], until=time.monotonic() + 60)
    assert [code_links.stored_at(h) for h in heads] == [candidate]
    ((sql, args),) = authority.sent
    assert pg_memory._EXACT_KEYS in sql and args[2] == ["a"] and ch.sql == []


async def test_under_postgres_a_stored_hint_head_reads_as_the_clickhouse_row_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head as the authority stores it, read without its ciphertext, answers each column
    of the hint's ClickHouse read with the value of the row ClickHouse holds of it. Fails
    when a column a path hint judges a link by differs by the authority, or when the read
    needs the head's content key."""
    row = _held(
        "k", ID["a"], user_id="u", verified_by="human:x", verified_at=datetime(2030, 1, 1),
        confirmed_at=datetime(2030, 6, 1),
    )  # fmt: skip
    authority = _Authority(monkeypatch, [_stored_head(row, opened=False)])
    ch = _Sent()
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    candidate = _named("k", ID["a"])._replace(user_id="u")
    (got,) = await code_links.path_hint_heads("o", [candidate], until=time.monotonic() + 60)
    assert ch.sql == []
    held = {c: row[c] for c in code_links._PATH_HINT_FIELDS if c not in ("mid", "sha")}
    assert got == held | {"mid": ID["a"], "sha": str(row["content_sha256"])}
    ((sql, _),) = authority.sent
    assert "content_key" not in sql


async def test_the_postgres_hint_fields_are_the_columns_the_clickhouse_read_selects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the hint's ClickHouse statement gains or loses a column the Postgres head
    is not cut to: the two authorities then answer different heads to the same hint, and
    a head that lacks a column of the identity is not found by where its link is stored."""
    ch = _Sent()
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    await code_links.path_hint_heads("o", [_named("k", ID["a"])], until=time.monotonic() + 60)
    (sql,) = ch.sql
    select = sql.split("FROM")[0].replace("SELECT", "")
    columns = tuple(c.split(" AS ")[-1].strip() for c in select.split(","))
    assert columns == code_links._PATH_HINT_FIELDS


def _read(key: str, mid: str, version: int, stored: str = "n") -> dict[str, Any]:
    """The identity and version of a memory of `n` as a report's ClickHouse read answers
    them, under the name its row is stored under."""
    return {
        "namespace": stored, "agent": "a", "user_id": "-", "session_id": "-",
        "memory_key": key, "mid": mid, "version": version,
    }  # fmt: skip


# The heads the authority serves of the memories `_REPORT_READ` names, none redacted: the
# first at the version ClickHouse read, the second, a row of the derived shadow, at a newer
# one, and none of the third (deleted there, or of a status no read serves).
_REPORT_READ = [
    _read("k1", ID["a"], 5),
    _read("k2", ID["b"], 7, shadow_of("n")),
    _read("k3", ID["c"], 2),
]
_REPORT_SERVED = [
    {c: r[c] for c in ("namespace", "agent", "user_id", "session_id", "memory_key")}
    | {"version": version, "redacted": False}
    for r, version in ((_REPORT_READ[0], 5), (_REPORT_READ[1], 9))
]
# One statement for the rows of a report: the version of the head served at each identity,
# under the name its row is stored under, and whether that head is redacted.
_REPORT_CHECK = (
    ["o", "o", "o"], ["n", "n", shadow_of("n")], ["a", "a", "a"], ["-", "-", "-"],
    ["-", "-", "-"], ["k1", "k3", "k2"], ["active", "conflicted"], ["n"],
)  # fmt: skip


def _stale(read: dict[str, Any], *, total: int) -> dict[str, Any]:
    """`read` as the stale links' ClickHouse statement answers its memory, with the number
    of memories it counts."""
    row = {k: v for k, v in read.items() if k not in ("namespace", "mid")}
    return row | {"stored_namespace": read["namespace"], "memory_id": read["mid"], "total": total}


# What a stale links read is asked besides its states.
_STALE: dict[str, Any] = {"trunk": "c", "tag_namespaces": [], "readable": ["c"], "limit": 10}


def _checked_once(authority: _Authority) -> None:
    ((sql, args),) = authority.sent
    assert args == _REPORT_CHECK
    assert sql.startswith(
        "SELECT c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, c.version, "
        f"c.row->>'redacted_at' IS NOT NULL AS redacted {pg_memory._EXACT_KEYS} "
        "WHERE (namespace = ANY($8::text[])) "
    )


async def test_under_postgres_a_stale_link_is_listed_while_the_authority_serves_its_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse answers the stale links of three memories. Fails when the report lists a
    link whose memory the authority does not serve at the version ClickHouse read (a
    memory rewritten, deleted or retired since its row was published), when the kept
    row's `total` is not ClickHouse's count, when the check is more than one statement
    for the rows or leaves the report's scope, or when the statement ClickHouse is sent
    differs by the authority."""
    read = [_stale(r, total=3) for r in _REPORT_READ]
    alone = _Sent(read)
    assert await code_links.stale_of_served("o", "n", ["changed"], ch=alone, **_STALE) == read  # type: ignore[arg-type]
    authority = _Authority(monkeypatch, _REPORT_SERVED)
    ch = _Sent(read)
    listed = await code_links.stale_of_served("o", "n", ["changed"], ch=ch, **_STALE)  # type: ignore[arg-type]
    assert [(r["memory_key"], r["total"]) for r in listed] == [("k1", 3)]
    assert ch.sql == alone.sql
    _checked_once(authority)


@pytest.mark.parametrize("total", [1, 3])
async def test_under_postgres_a_stale_read_whose_rows_all_left_reports_no_count_of_none(
    monkeypatch: pytest.MonkeyPatch, total: int
) -> None:
    """ClickHouse answers the newest checked stale link of the memories it counts, one
    or three, and the authority serves that memory at a newer version: a rewrite, or a
    write that changes no link input, such as a lock, after which the memory is still
    stale. Fails when the read lists the link, or answers a row the authority does not
    serve as read to carry the count; or when a caller that reports `total` (`counted`)
    is answered no link, which reads as no stale memory."""
    _Authority(monkeypatch, [_REPORT_SERVED[1]])
    read = [_stale(_REPORT_READ[1], total=total)]
    assert await code_links.stale_of_served("o", "n", ["changed"], ch=_Sent(read), **_STALE) == []  # type: ignore[arg-type]
    with pytest.raises(code_links.ListedRowsLeft):
        await code_links.stale_of_served(
            "o",
            "n",
            ["changed"],
            ch=_Sent(read),  # type: ignore[arg-type]
            **_STALE,
            counted=True,
        )


async def test_a_stale_read_that_lists_no_link_counts_none_for_a_caller_that_reports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse answers no stale link. Fails when the read refuses a caller that reports
    `total` under either authority: no row was listed, so none left, and the count of
    none is ClickHouse's own. Under Postgres no statement is sent for no row."""
    asked = _STALE | {"counted": True}
    assert await code_links.stale_of_served("o", "n", ["changed"], ch=_Sent([]), **asked) == []  # type: ignore[arg-type]
    authority = _Authority(monkeypatch, [])
    assert await code_links.stale_of_served("o", "n", ["changed"], ch=_Sent([]), **asked) == []  # type: ignore[arg-type]
    assert authority.sent == []


async def test_under_postgres_a_redacted_head_is_read_as_its_redaction_leaves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse answers a memory with its text at the version the authority serves, and
    the authority holds that head redacted: a redaction keeps the version, and ClickHouse
    is scrubbed after it. Fails when the read of the memories a link pass may link answers
    the text ClickHouse still holds, which `namespace.validate` reads for names of code,
    or the set-aside note among its tags, free text a person wrote that a redaction drops,
    or changes a column a redaction keeps; or when the stale links, which read none of
    the cleared fields, lose or change the memory's row."""
    _Authority(monkeypatch, [_REPORT_SERVED[0] | {"redacted": True}])
    tags = ["repo:x", f"{SET_ASIDE_NOTE}ask the owner"]
    held = _REPORT_READ[0] | {"value": '"see `pkg.mod.fn`"', "tags": tags, "files": []}
    (linkable,) = await code_links.linkable_of_namespace("o", "n", limit=10, ch=_Sent([held]))  # type: ignore[arg-type]
    assert linkable == held | {"value": REDACTED_VALUE, "tags": ["repo:x"]}
    stale = [_stale(_REPORT_READ[0], total=1)]
    ch = _Sent(stale)
    assert await code_links.stale_of_served("o", "n", ["changed"], ch=ch, **_STALE) == stale  # type: ignore[arg-type]


async def test_under_postgres_a_memory_is_linkable_while_the_authority_serves_it_as_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse answers three served memories a link pass may link. Fails when the read
    answers a memory the authority does not serve at the version ClickHouse read, when the
    check is more than one statement for the rows or leaves the report's scope, or when
    the statement ClickHouse is sent differs by the authority."""
    alone = _Sent(_REPORT_READ)
    assert await code_links.linkable_of_namespace("o", "n", limit=10, ch=alone) == _REPORT_READ  # type: ignore[arg-type]
    authority = _Authority(monkeypatch, _REPORT_SERVED)
    ch = _Sent(_REPORT_READ)
    linkable = await code_links.linkable_of_namespace("o", "n", limit=10, ch=ch)  # type: ignore[arg-type]
    assert [r["memory_key"] for r in linkable] == ["k1"]
    assert ch.sql == alone.sql
    _checked_once(authority)


async def test_under_postgres_a_linkable_read_whose_memories_all_left_reports_no_count_of_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse answers two memories a link pass may link, and the authority serves
    neither at the version read. Fails when the read answers no memory: its caller counts
    the unlinked ones, and a count of none would say the namespace holds none. A read
    ClickHouse answers no row to counts none, with no statement sent to the authority."""
    authority = _Authority(monkeypatch, [_REPORT_SERVED[1]])
    with pytest.raises(code_links.ListedRowsLeft):
        await code_links.linkable_of_namespace("o", "n", limit=10, ch=_Sent(_REPORT_READ[1:]))  # type: ignore[arg-type]
    assert len(authority.sent) == 1
    assert await code_links.linkable_of_namespace("o", "n", limit=10, ch=_Sent([])) == []  # type: ignore[arg-type]
    assert len(authority.sent) == 1


async def test_under_postgres_a_copy_under_another_agent_is_judged_by_its_own_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse answers a memory and its copy restored under another agent, which keeps
    the memory's id and key, each at the version it read; the authority serves the
    original at that version and the copy at a newer one. Fails when a report judges a row
    by the head of another writer's row under its key: the original would leave the list
    with the copy, by the copy's newer version."""
    original = _read("k1", ID["a"], 5)
    copy = original | {"agent": "b", "version": 6}
    served = [
        {c: r[c] for c in ("namespace", "agent", "user_id", "session_id", "memory_key")}
        | {"version": version, "redacted": False}
        for r, version in ((original, 5), (copy, 8))
    ]
    authority = _Authority(monkeypatch, served)
    ch = _Sent([copy, original])
    assert await code_links.linkable_of_namespace("o", "n", limit=10, ch=ch) == [original]  # type: ignore[arg-type]
    ((_, args),) = authority.sent
    assert args[2] == ["a", "b"]


async def test_under_postgres_a_long_identity_list_is_read_in_slices_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3,000 short identities, each with a served memory: the ids of a slice take more
    bytes than its identities, and every statement's two lists fit a field."""
    idents = [("n", "a", "-", "-", f"{n:04d}") for n in range(3000)]
    ids = {i: f"00000000-0000-0000-0000-{n:012d}" for n, i in enumerate(idents)}

    async def served_ids_at(org: str, part: list[tuple[str, ...]], label: object) -> list[str]:
        return [ids[i] for i in part]

    sent: list[dict[str, list[object]]] = []

    class _Sizes:
        async def query_all(self, sql: str, params: dict[str, list[object]]) -> list:
            sent.append(params)
            return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "served_ids_at", served_ids_at)
    assert await code_links.live_links("o", idents, ch=_Sizes()) == []  # type: ignore[arg-type]
    assert len(sent) > 1
    assert [i for params in sent for i in params["ids"]] == idents
    for params in sent:
        assert [ids[i] for i in params["ids"]] == params["mids"]  # type: ignore[index]
        for name in ("ids", "mids"):
            assert fits(params[name])


async def test_the_reads_by_memory_take_their_keys_from_the_index_first() -> None:
    reads: list[str] = []
    await code_links.for_memories("o", [ID["a"]], ch=_Recording(reads))
    await code_links.link_states("o", ["n"], [ID["a"]], ch=_Recording(reads))
    await code_links.live_links("o", [("n", "a", "-", "-", "k-a")], ch=_Recording(reads))
    by_key = f"({code_links._KEY}) IN (SELECT {code_links._KEY} FROM loom.memory_code_links WHERE"
    assert [sql.split(by_key)[1].strip() for sql in reads] == [
        "org = {org:String} AND memory_id IN {ids:Array(UUID)})",
        "org = {org:String} AND namespace IN {ns:Array(String)} AND memory_id IN {ids:Array(UUID)})",
        "org = {org:String} AND memory_id IN (SELECT memory_id FROM loom.memory FINAL WHERE "
        "org = {org:String} AND (namespace = {ls_t0:String}) AND (namespace, agent, user_id, "
        "session_id, memory_key) IN "
        "{ids:Array(Tuple(String, String, String, String, String))} AND tombstoned_at IS NULL "
        "AND status IN ('active', 'conflicted')))",
    ]


async def test_the_links_of_a_long_identity_list_are_all_answered(tmp_path: Path) -> None:
    """2,000 links of served memories whose keys are 100 characters long, read by identity:
    every link is answered, from statements whose parameters each fit."""
    ch = clickhouse_local.FieldBoundCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_code_links")
    )
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, version) SELECT 'o', 'n', 'a', '-', '-', "
        "concat(leftPad(toString(number), 4, '0'), repeat('k', 96)), generateUUIDv4(), 'text', "
        "'active', 1 FROM numbers(2000)"
    )
    await ch.execute(
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, state, version) SELECT org, 'c', "
        "'src/z.py', 'f', namespace, memory_id, memory_key, agent, 'fresh', 1 FROM loom.memory"
    )
    idents = [("n", "a", "-", "-", f"{n:04d}" + "k" * 96) for n in range(2000)]
    ch.statements = 0
    links = await code_links.live_links("o", idents, ch=ch)
    assert sorted(r["memory_key"] for r in links) == [i[4] for i in idents]
    assert ch.statements > 1


def _memory(
    key: str,
    mid: str,
    version: int,
    *,
    gone: bool = False,
    status: str = "active",
    pinned: int = 0,
    confidence: float = 0.5,
    user: str = "-",
    session: str = "-",
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, tombstoned_at, pinned, confidence, version) VALUES "
        f"('o', 'n', 'a', '{user}', '{session}', '{key}', '{mid}', '\"text of {key}\"', "
        f"'{status}', {'now()' if gone else 'NULL'}, {pinned}, {confidence}, {version})"
    )


def _memory_ch(*rows: str) -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"), "SYSTEM STOP MERGES loom.memory", *rows
    )


def _named(key: str, mid: str) -> code_links.StoredAt:
    return code_links.StoredAt("n", "a", "-", "-", key, mid)


async def test_a_linked_memory_is_read_by_its_identity_while_it_holds_the_linked_id() -> None:
    ch = _memory_ch(
        _memory("k1", ID["a"], 1),  # served
        _memory("k2", ID["b"], 1),
        _memory("k2", ID["c"], 2),  # a restore put another id under the key
        _memory("k3", ID["d"], 1),
        _memory("k3", ID["d"], 2, gone=True),  # deleted
    )
    linked = [_named("k1", ID["a"]), _named("k2", ID["b"]), _named("k3", ID["d"])]
    heads = await code_links.heads_by_identity("o", linked, scope=WHOLE_NAMESPACE, ch=ch)
    # the deleted head is read, and the links of a deleted memory are dropped after
    assert sorted((h["memory_key"], h["tombstoned_at"] is not None) for h in heads) == [
        ("k1", False),
        ("k3", True),
    ]
    served = await code_plane_reads.served_excerpts("o", ["n"], linked, limit=3, ch=ch)
    assert [(r["memory_key"], r["excerpt"]) for r in served] == [("k1", "text of k1")]
    assert served[0]["created_at"]  # when it was first written, for the lesson's `first_written`


async def test_the_heads_read_stays_inside_the_read_scope() -> None:
    """Heads of one user in two sessions and of a second user, each named by its
    identity: under `own_user` the read answers the first user's, under `own_session`
    that session's, and over the whole namespace all three. Each form narrows by the six
    columns of the sort key."""
    rows = (
        _memory("k1", ID["a"], 1, user="u1", session="s1"),
        _memory("k2", ID["b"], 1, user="u1", session="s2"),
        _memory("k3", ID["c"], 1, user="u2", session="s1"),
    )
    ch = _memory_ch(*rows)
    linked = [
        code_links.StoredAt("n", "a", "u1", "s1", "k1", ID["a"]),
        code_links.StoredAt("n", "a", "u1", "s2", "k2", ID["b"]),
        code_links.StoredAt("n", "a", "u2", "s1", "k3", ID["c"]),
    ]
    own_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")

    async def keys(scope: ReadFilters) -> list[str]:
        heads = await code_links.heads_by_identity("o", linked, scope=scope, ch=ch)
        return sorted(h["memory_key"] for h in heads)

    assert await keys(own_user) == ["k1", "k2"]
    assert await keys(own_session) == ["k1"]
    assert await keys(WHOLE_NAMESPACE) == ["k1", "k2", "k3"]

    recorded = _Statements()
    for scope in (WHOLE_NAMESPACE, own_user, own_session):
        await code_links.heads_by_identity("o", linked, scope=scope, ch=recorded)
    setup = [clickhouse_local.ddl("memory"), rows[0]]
    sort_key = ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
    assert [_primary_keys(setup, sql, params) for sql, params in recorded.reads] == [sort_key] * 3
    assert ["scope_uid" in p for _, p in recorded.reads] == [False, True, True]
    assert ["scope_sid" in p for _, p in recorded.reads] == [False, False, True]


# What a head read for a hit's code state answers: the identity, the id, what its links
# and a person's hold are judged by, and its clear times (`code_change.clear_times`).
_SERVED_HEAD = {
    "namespace", "agent", "user_id", "session_id", "memory_key", "mid", "tags", "files", "sha",
    "pinned", "lock_mode", "lock_until", "verified_by", "verified_sha256", "verified_at",
    "confirmed_at",
}  # fmt: skip


async def test_the_head_read_answers_only_the_identities_it_is_given() -> None:
    """Three served heads under one (namespace, key), of one user in two sessions and of
    a second user, a deleted head and a superseded one: asked for one identity the read
    answers that head and no other, a deleted or superseded head is not answered, and
    under the `own_session` scope of the user's other session and the `own_user` scope of
    the other user it answers none."""
    rows = (
        _memory("k", ID["a"], 1, user="u1", session="s1"),
        _memory("k", ID["b"], 1, user="u1", session="s2"),
        _memory("k", ID["c"], 1, user="u2", session="s1"),
        _memory("gone", ID["d"], 1, user="u1", session="s1", gone=True),
        _memory("old", ID["e"], 1, user="u1", session="s1", status="superseded"),
    )
    ch = _memory_ch(*rows)
    asked = [("n", "a", "u1", "s1", key) for key in ("k", "gone", "old")]

    async def held(scope: ReadFilters) -> list[tuple[str, str, str]]:
        heads = await code_links.served_heads("o", asked, scope=scope, ch=ch)
        assert all(set(h) == _SERVED_HEAD for h in heads)
        return [(h["user_id"], h["session_id"], h["mid"]) for h in heads]

    assert await held(WHOLE_NAMESPACE) == [("u1", "s1", ID["a"])]
    assert await held(ReadFilters(scope="own_session", user_id="u1", session_id="s1")) == [
        ("u1", "s1", ID["a"])
    ]
    assert await held(ReadFilters(scope="own_session", user_id="u1", session_id="s2")) == []
    assert await held(ReadFilters(scope="own_user", user_id="u2", session_id=None)) == []


async def test_the_head_read_selects_no_value_and_narrows_by_the_identity() -> None:
    """Under each read scope the statement names no `value` and narrows by the six
    columns of the sort key."""
    recorded = _Statements()
    own_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
    for scope in (WHOLE_NAMESPACE, own_user, own_session):
        await code_links.served_heads("o", [("n", "a", "u1", "s1", "k")], scope=scope, ch=recorded)
    setup = [clickhouse_local.ddl("memory"), _memory("k", ID["a"], 1, user="u1", session="s1")]
    sort_key = ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
    assert not any("value" in sql for sql, _ in recorded.reads)
    assert [_primary_keys(setup, sql, params) for sql, params in recorded.reads] == [sort_key] * 3
    assert ["scope_uid" in p for _, p in recorded.reads] == [False, True, True]
    assert ["scope_sid" in p for _, p in recorded.reads] == [False, False, True]


async def test_a_long_identity_list_is_read_in_slices(tmp_path: Path) -> None:
    """2,000 identities whose keys are 100 characters long are more than one parameter
    carries: every head is answered, from statements whose parameters each fit."""
    ch = clickhouse_local.FieldBoundCH(tmp_path, clickhouse_local.ddl("memory"))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, version) SELECT 'o', 'n', 'a', '-', '-', "
        "concat(leftPad(toString(number), 4, '0'), repeat('k', 96)), generateUUIDv4(), "
        "'\"text\"', 'active', 1 FROM numbers(2000)"
    )
    idents = [("n", "a", "-", "-", f"{n:04d}" + "k" * 96) for n in range(2000)]
    ch.statements = 0
    heads = await code_links.served_heads("o", idents, scope=WHOLE_NAMESPACE, ch=ch)
    assert sorted(h["memory_key"] for h in heads) == [i[4] for i in idents]
    assert ch.statements > 1


async def test_the_head_read_reads_the_rows_beside_its_identities_not_the_namespace(
    tmp_path: Path,
) -> None:
    """4,000 served heads in one namespace, 200 users each holding the same 20 keys: the
    read of one user's eight heads answers those eight and reads the granules that hold
    them, not every row of the namespace under those keys."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory"))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, version) SELECT 'o', 'n', 'a', "
        "concat('u', leftPad(toString(intDiv(number, 20)), 3, '0')), '-', "
        "concat('k', leftPad(toString(number % 20), 2, '0')), generateUUIDv4(), "
        "'\"text\"', 'active', 1 FROM numbers(4000)"
    )
    await ch.execute("OPTIMIZE TABLE loom.memory FINAL")
    idents = [("n", "a", "u007", "-", f"k{n:02d}") for n in range(8)]
    heads = await code_links.served_heads("o", idents, scope=WHOLE_NAMESPACE, ch=ch)
    assert sorted(h["memory_key"] for h in heads) == [i[4] for i in idents]
    assert {h["user_id"] for h in heads} == {"u007"}
    recorded = _Statements()
    await code_links.served_heads("o", idents, scope=WHOLE_NAMESPACE, ch=recorded)
    ((sql, params),) = recorded.reads
    # two granules of the table's 128 rows at most: the eight heads lie side by side
    assert ch.rows_read(sql, params) <= 256


async def test_no_memory_named_reads_nothing() -> None:
    class _CH:
        async def query_all(self, sql: str, params: object = None) -> list:
            raise AssertionError("read")

    assert await code_links.heads_by_identity("o", [], scope=WHOLE_NAMESPACE, ch=_CH()) == []
    assert await code_plane_reads.served_excerpts("o", ["n"], [], limit=3, ch=_CH()) == []


async def test_the_excerpt_read_keeps_the_best_rows_up_to_its_limit() -> None:
    ch = _memory_ch(
        _memory("k1", ID["a"], 1, confidence=0.9),
        _memory("k2", ID["b"], 1, pinned=1, confidence=0.1),  # pinned, but its code changed
        _memory("k3", ID["c"], 1, pinned=1, confidence=0.2),
        _memory("k4", ID["d"], 1, confidence=0.3),
        _memory("k5", ID["e"], 1, confidence=0.95, gone=True),  # deleted: never a candidate
    )
    linked = [_named(f"k{n}", ID[c]) for n, c in enumerate("abcde", 1)]
    served = await code_plane_reads.served_excerpts(
        "o", ["n"], linked, limit=3, changed=[_named("k2", ID["b"])], ch=ch
    )
    # code that still matches first, then pinned, then the most confident
    assert [r["memory_key"] for r in served] == ["k3", "k1", "k4"]
    everything = await code_plane_reads.served_excerpts("o", ["n"], linked, limit=10, ch=ch)
    # with no changed code, the two pinned rank by confidence
    assert [r["memory_key"] for r in everything] == ["k3", "k2", "k1", "k4"]
