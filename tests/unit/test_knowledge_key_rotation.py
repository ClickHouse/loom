"""A purge of a knowledge source's older versions under the Postgres authority makes the
source's content key again when it keeps rows of the source (`pg_documents.rotate_keys`,
storage-authority.md, "Content keys"): the statements each purge sends, in order, against
a fake connection. What they do on Postgres is
tests/integration/test_pg_sealed_documents.py's."""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag

from server.core import content_keys, pg
from server.core.seal import SEALED, seal_content, unseal_content
from server.knowledge.domain import sealed_documents
from server.knowledge.domain.sealed_documents import LISTED, ROTATED_KEYS, name_key_id
from server.knowledge.store import pg_documents

OLD, NEW = os.urandom(32), os.urandom(32)
URI = "kb://a"
PUBLISHED_AT = datetime(2026, 1, 2, 3, tzinfo=UTC)
TEXT = {"content": "version 3's text", "description": "said of a"}
LISTED_TEXT = {"content_preview": "version 3's text", "description": "said of a"}


class _Conn:
    """A Postgres connection that records each statement with its arguments. It holds a
    live head of `URI` at revision 3, a delivery and a published copy of that version
    sealed under `OLD`, and the source's key: `OLD` until the rotation deletes it, `NEW`
    once a commit's insert made it again."""

    def __init__(self, *, keyed: bool = True) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.key = OLD if keyed else None

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    async def execute(self, sql: str, *args: Any) -> None:
        self.sent.append((sql, args))
        if sql == ROTATED_KEYS:
            self.key = None
        elif sql == content_keys._INSERT_KEYS and self.key is None:
            self.key = NEW

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        if "FROM loom.knowledge_heads" in sql and "FOR UPDATE" in sql:
            return [
                {"source_uri": URI, "revision": 3, "version": 3, "deleted": False, "doc_id": "d3"}
            ]
        if sql == content_keys._READ_KEYS:
            if self.key is None:
                return []
            return [
                {"org": o, "namespace": n, "key_id": k, "key": self.key}
                for o, n, k in zip(*args, strict=True)
            ]
        if sql.startswith("SELECT source_uri, version") and "pg_column_size" in sql:
            row: dict[str, Any] = {"source_uri": URI, "version": 3, "size": 100}
            if "published_at" in sql:
                row["published_at"] = PUBLISHED_AT
            return [row]
        if "t.row FROM" in sql:
            stored = {"version": 3, SEALED: seal_content(TEXT, OLD)}
            row = {
                "source_uri": URI,
                "version": 3,
                "row": {**stored, LISTED: seal_content(LISTED_TEXT, OLD)},
            }
            if "published_at" in sql:
                row["published_at"] = PUBLISHED_AT
            return [row]
        return []

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.sent.append((sql, args))
        return 0  # DROP_KEYS: the head holds the key

    def index(self, test: Any) -> list[int]:
        return [i for i, (sql, _) in enumerate(self.sent) if test(sql)]


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> _Conn:
    c = _Conn()

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield c

    monkeypatch.setattr(pg, "dedicated", dedicated)
    return c


async def _purge(floor: int) -> None:
    await pg_documents._purge_by_uris(
        "o", "n", [URI], [], ([floor], [floor], [False]), [None], ["e1"]
    )


async def test_a_purge_below_a_kept_head_makes_its_sources_key_again_in_order(
    conn: _Conn,
) -> None:
    """Under the namespace's document lock held alone: the kept rows read and locked, the
    old key deleted, a new key inserted under the same id, the kept rows sealed again under
    it, and the org marked owed a retirement last, under the purge's saga. Fails when the
    purge deletes rows below a head and leaves the source's key, which opens what it
    deleted from freed pages, the WAL and base backups for as long as the source lives."""
    await _purge(3)
    lock = conn.index(lambda s: s.startswith("SELECT pg_advisory_xact_lock("))
    kept = conn.index(lambda s: "pg_column_size(row)" in s)
    delete = conn.index(lambda s: s == ROTATED_KEYS)
    insert = conn.index(lambda s: s == content_keys._INSERT_KEYS)
    resealed = conn.index(lambda s: s.startswith("UPDATE loom.knowledge_") and "k.sealed" in s)
    mark = conn.index(lambda s: s == content_keys._MARK)
    assert len(lock) == len(delete) == len(insert) == len(mark) == 1
    assert len(kept) == len(resealed) == 2
    assert lock[0] < min(kept) and max(kept) < delete[0] < insert[0] < min(resealed)
    assert max(resealed) < mark[0] == len(conn.sent) - 1
    assert conn.sent[delete[0]][1] == ("o", "n", [name_key_id(URI)])
    assert conn.sent[mark[0]][1] == ("o", ["e1"])
    tables = [conn.sent[i][0].split()[1] for i in resealed]
    assert tables == ["loom.knowledge_deliveries", "loom.knowledge_published"]
    for i in resealed:
        (values,) = conn.sent[i][1][-1:]
        (sealed,) = values
        assert set(sealed) == {SEALED, LISTED}  # the row's other fields are kept as stored
        assert unseal_content(sealed[SEALED], NEW) == TEXT
        assert unseal_content(sealed[LISTED], NEW) == LISTED_TEXT
        with pytest.raises(InvalidTag):
            unseal_content(sealed[SEALED], OLD)
    copies = conn.sent[resealed[1]][1]
    assert copies[2:5] == ([URI], [3], [PUBLISHED_AT])


async def test_a_purge_with_no_floor_keeps_the_key_and_the_org_unmarked(conn: _Conn) -> None:
    """A floor of 0 deletes nothing below it (a write the purge's lock found since its first
    read): no key is made again, and the org is not marked owed a retirement for nothing."""
    await _purge(0)
    assert not conn.index(lambda s: s in (ROTATED_KEYS, content_keys._MARK))


async def test_a_source_with_no_key_is_left_alone(conn: _Conn) -> None:
    conn.key = None
    await _purge(3)
    assert not conn.index(lambda s: s in (ROTATED_KEYS, content_keys._INSERT_KEYS))
    assert not conn.index(lambda s: s == content_keys._MARK)


def test_a_reseal_opens_with_the_old_key_and_seals_under_the_new() -> None:
    sealed = {SEALED: seal_content(TEXT, OLD)}
    again = sealed_documents.reseal(sealed, OLD, NEW)
    assert set(again) == {SEALED} and unseal_content(again[SEALED], NEW) == TEXT
    with pytest.raises(InvalidTag):
        sealed_documents.reseal(sealed, NEW, OLD)


def test_a_reseal_page_ends_past_its_byte_bound() -> None:
    bound = pg_documents._RESEAL_BYTES
    rows = [{"size": bound - 1}, {"size": 1}, {"size": bound * 2}, {"size": 5}]
    assert pg_documents._pages(rows) == [rows[:2], rows[2:3], rows[3:]]
    assert pg_documents._pages([]) == []
