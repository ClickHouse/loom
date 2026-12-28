"""The statements of a content shard's code rows, centres and bitmaps
(server/knowledge/store/vector_codes.py), without a server: the read of the vectors a batch
codes again is a read by key, content version first, with the keyed-read settings, and the
reads of the centres keep the defaults; a code row carries its vector's sign code; a bitmap
rebuild recomputes each row it deletes from the groups the namespace keeps, as a batch
writes them, and binds no list longer than one form field carries.
tests/integration/test_content_writers_pg.py runs them on ClickHouse."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import numpy as np

from server.core import ch, ch_params
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    BitmapRow,
    Group,
    Member,
)
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.domain.vector_lists import ChunkVector
from server.knowledge.store import vector_codes as store

SRC = UUID("22222222-2222-4222-8222-222222222222")
ANA, BOB = b"a" * 16, b"b" * 16


class _Client:
    """A shard client that records each statement, its settings and each insert."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        self.answers = answers or {}
        self.inserted: dict[str, list[dict[str, Any]]] = {}

    async def query_all(
        self, sql: str, params: dict[str, Any], settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, params, settings))
        marker = sql.split("*/")[0]
        return next((rows for m, rows in self.answers.items() if m in marker), [])

    async def execute(self, sql: str, params: dict[str, Any], *, form_params: bool) -> int:
        assert form_params
        self.sent.append((sql, params, None))
        return 0

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted[table] = rows


async def test_the_vectors_a_batch_codes_again_are_read_by_key_with_the_keyed_settings() -> None:
    row = {
        "doc_key_hex": "0a" * 16,
        "content_version": 5,
        "chunk": 2,
        "model": "m",
        "vector": [1, -1],
    }
    client = _Client({"vectors_to_code": [row]})
    found = await store.vectors_of(client, 7, 9, {(b"\x0a" * 16, 5)}, ["m"])  # type: ignore[arg-type]
    [chunk] = found
    assert (chunk.doc_key, chunk.content_version, chunk.chunk, chunk.model) == (
        b"\x0a" * 16,
        5,
        2,
        "m",
    )
    assert chunk.values.dtype == np.int8 and chunk.values.tolist() == [1, -1]
    [(sql, params, settings)] = client.sent
    assert settings == ch.SHARD_KEYED_READ
    # `vectors`' key leads with the content version: the statement names the versions.
    assert "content_version IN {versions:Array(UInt64)}" in sql
    assert params["versions"] == [5] and params["keys"] == [(b"\x0a" * 16, 5)]


async def test_the_centre_reads_keep_the_default_settings() -> None:
    client = _Client({"vector_centres": [{"list": 1 << 24, "centre": [1, 2], "scale": 0.5}]})
    await store.generations(client, 7, 9)  # type: ignore[arg-type]
    centres = await store.centres(client, 7, 9, "m", 1)  # type: ignore[arg-type]
    assert centres.vectors.tolist() == [[0.5, 1.0]]
    assert [s for _, _, s in client.sent] == [None, None]


def test_a_code_row_carries_its_vectors_sign_code_list_and_group_index() -> None:
    values = np.array([3, -1, 0, 127], dtype=np.int8)
    vector = ChunkVector(b"\x0a" * 16, 5, 2, "m", values)
    assert store.code_row(7, 9, vector, list_=1 << 24 | 3, group_index=4) == {
        "org_id": 7,
        "ns_id": 9,
        "model": "m",
        "list": 1 << 24 | 3,
        "doc_key": b"\x0a" * 16,
        "content_version": 5,
        "chunk": 2,
        "code": list(sign_code(values)),
        "group_index": 4,
    }


def test_a_rebuilt_row_holds_the_kept_groups_of_its_principal_and_source() -> None:
    one, two, wide = b"\x01" * 16, b"\x02" * 16, b"\x03" * 16
    holders = {
        (ANA, NIL_SOURCE),
        (BOB, SRC),
        (PRINCIPAL_NAMESPACE, SRC),
        (PRINCIPAL_ALL, SRC),
        # Its only group was deleted: it is deleted and gets no row.
        (b"c" * 16, NIL_SOURCE),
    }
    kept = [
        (Group(one, SRC, members=(Member(ANA),)), 4),
        (Group(two, SRC, members=(Member(ANA), Member(BOB, fetch_only=True))), 5),
        (Group(wide, SRC, namespace_wide=True), 6),
    ]
    rows = store._rebuilt(holders, kept, {4: 10, 5: 1, 6: 100, 9: 7})
    assert sorted(rows) == sorted(
        [
            BitmapRow(ANA, NIL_SOURCE, (4, 5), 11),
            BitmapRow(BOB, SRC, (5,), 1),
            BitmapRow(PRINCIPAL_NAMESPACE, SRC, (6,), 100),
            BitmapRow(PRINCIPAL_ALL, SRC, (4, 5, 6), 111),
        ]
    )
    # A row no holder names is never written, whatever the groups name.
    assert store._rebuilt({(ANA, NIL_SOURCE)}, kept, {}) == [BitmapRow(ANA, NIL_SOURCE, (4, 5), 0)]


def _lists(params: dict[str, Any]) -> list[list[Any]]:
    return [v for v in params.values() if isinstance(v, list)]


async def test_a_rebuild_of_thousands_of_holders_binds_each_list_within_one_field() -> None:
    """5,000 holder rows (3,000 principals under no source, and `ALL` under each of 2,000
    sources) hold ten thousand indexes, past what one form field carries; the one stored
    group, of ten members, is what the rebuild writes back: every list of every statement
    fits one field, and the delete still names every holder, in one statement."""
    principals = [n.to_bytes(16, "big") for n in range(1, 3_001)]
    sources = [UUID(int=n) for n in range(1, 2_001)]
    holders = [{"principal_hex": p.hex(), "source": str(NIL_SOURCE)} for p in principals]
    holders += [{"principal_hex": PRINCIPAL_ALL.hex(), "source": str(s)} for s in sources]
    group = {
        "group_hex": (b"\x07" * 16).hex(),
        "group_index": 3,
        "source_id": str(sources[0]),
        "namespace_wide": 0,
    }
    members = [
        {"group_hex": group["group_hex"], "principal_hex": p.hex(), "fetch_only": 0}
        for p in principals[:10]
    ]
    client = _Client(
        {
            "bitmap_holders": holders,
            "access_groups_holding": [group],
            "access_group_members": members,
        }
    )
    indexes = range(1 << 26, (1 << 26) + 10_000)
    assert not ch_params.fits(list(indexes))
    rebuilt = await store.rebuild_bitmaps(client, 7, 9, indexes)  # type: ignore[arg-type]
    for sql, params, _ in client.sent:
        for value in _lists(params):
            assert ch_params.fits(value), sql.split("*/")[0]
    # The holders' reads cover every index given.
    read = [i for sql, p, _ in client.sent if "bitmap_holders" in sql for i in p["indexes"]]
    assert read == list(indexes)
    # One delete names every holder, over as many parameters as they need.
    [(sql, params, _)] = [s for s in client.sent if "bitmap_rebuild */ DELETE" in s[0]]
    deleted = {tuple(k) for v in _lists(params) for k in v}
    assert len(_lists(params)) > 1 and len(deleted) == len(holders) == 5_000
    # The ten members and the group's source get their rows again, and no one else.
    assert rebuilt == 11 == len(client.inserted["access_principal_groups"])


def test_a_bitmap_row_is_inserted_as_plain_indexes() -> None:
    row = store.bitmap_row(7, 9, BitmapRow(ANA, NIL_SOURCE, (4, 5), 3))
    assert row == {
        "org_id": 7,
        "ns_id": 9,
        "principal": ANA,
        "source": NIL_SOURCE,
        "indexes": [4, 5],
        "row_count": 3,
    }
    assert groups.bitmap_rows([], {}) == []
