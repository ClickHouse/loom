"""The statements of a content shard's code rows, centres and bitmaps
(server/knowledge/store/vector_codes.py), without a server: the read of the vectors a batch
codes again is a read by key, content version first, with the keyed-read settings, and the
reads of the centres keep the defaults; a code row carries its vector's sign code; a bitmap
rebuild recomputes each row it deletes from the groups the namespace keeps, as a batch
writes them, and binds no list longer than one form field carries. A training's scans (its
sample, its re-list's pages, the uncoded keys and their pages' vectors, the centre layout)
keep the defaults and its mark read is keyed; the uncoded keys are read whole off one
anti-join before each page reads its vectors by its keys; a re-listed row keeps its
group index and `ins_time`; a complete row records its lists and rows; a training's deletes
keep one generation, and a recompute inserts its centres before it deletes the rows they
replace. tests/integration/test_content_writers_pg.py runs them on ClickHouse."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import numpy as np

from server.core import ch, ch_params, ch_stream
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


# -- training ---------------------------------------------------------------------------------


class _Shard(_Client):
    """A shard client that also streams RowBinary answers, inserts and mutates, recording
    each statement with its settings, and each insert and mutation in order."""

    def __init__(
        self,
        answers: dict[str, list[dict[str, Any]]] | None = None,
        streams: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(answers)
        self.streams = streams or {}
        self.done: list[tuple[str, Any]] = []
        self.external: list[Any] = []
        # Each stream's marker as it opened and as it closed, in order.
        self.streamed: list[tuple[str, str]] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any],
        settings: dict[str, Any] | None = None,
        external_data: Any = None,
    ) -> list[dict[str, Any]]:
        self.external.append(external_data)
        return await super().query_all(sql, params, settings)

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    @contextlib.asynccontextmanager
    async def raw_stream(
        self,
        sql: str,
        params: dict[str, Any],
        settings: dict[str, Any] | None = None,
        external_data: Any = None,
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        self.sent.append((sql, params, settings))
        self.external.append(external_data)
        marker = sql.split("*/")[0]
        answer = next((c for m, c in self.streams.items() if m in marker), [])
        # An answer may be read off the tables the statement sent.
        chunks = answer(external_data) if callable(answer) else answer

        async def body() -> AsyncIterator[bytes]:
            for c in chunks:
                yield c

        name = marker.split("content:")[-1].strip()
        self.streamed.append(("open", name))
        yield body()
        self.streamed.append(("closed", name))

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.done.append(("insert", (table, rows)))

    async def execute(self, sql: str, params: dict[str, Any], *, form_params: bool = False) -> int:
        self.sent.append((sql, params, None))
        self.done.append(("execute", (sql, params)))
        return 0


def _rowbinary(columns: tuple[tuple[str, str], ...], dim: int, rows: list[dict[str, Any]]) -> bytes:
    layout = ch_stream.vector_layout(columns, dim)
    out = np.zeros(len(rows), dtype=layout)
    for i, row in enumerate(rows):
        for name, value in row.items():
            out[name][i] = value
        for name, kind in columns:
            if kind == ch_stream.VECTOR:
                out[f"{name}_len"][i] = dim
    return out.tobytes()


DOC_A, DOC_B = b"\x0a" * 16, b"\x0b" * 16


def _page_rows() -> list[dict[str, Any]]:
    return [
        {
            "list": 1 << 24,
            "doc_key": DOC_A,
            "content_version": 5,
            "chunk": 0,
            "group_index": 3,
            "ins_ms": 1_700_000_000_123,
            "found": 1,
            "vec": [1, -2],
        },
        {
            "list": 1 << 24 | 1,
            "doc_key": DOC_B,
            "content_version": 6,
            "chunk": 2,
            "group_index": 4,
            "ins_ms": 1_700_000_000_456,
            "found": 0,
            "vec": [0, 0],
        },
    ]


async def test_a_code_page_reads_its_rows_and_their_vectors_off_one_stream() -> None:
    body = _rowbinary(store._CODE_PAGE_ROW, 2, _page_rows())
    client = _Shard(streams={"code_page": [body[:7], body[7:]]})
    page = await store.code_page(client, 7, 9, "m", 1, dim=2, rows=100, after=None)  # type: ignore[arg-type]
    assert page is not None
    assert page.lists.tolist() == [1 << 24, 1 << 24 | 1]
    assert page.doc_keys == [DOC_A, DOC_B]
    assert page.found.tolist() == [True, False] and page.values.dtype == np.int8
    assert page.values.tolist() == [[1, -2], [0, 0]] and page.groups.tolist() == [3, 4]
    assert page.last() == (1 << 24 | 1, DOC_B, 6, 2)
    [(sql, params, settings)] = client.sent
    # The whole generation's lists; `vectors` read by the page's content versions.
    assert (params["first"], params["last"]) == store.generation_range(1)
    assert "content_version IN (SELECT content_version FROM page)" in sql
    assert params["from_start"] is True
    # The next page starts past the last key, in the same statement, a background scan
    # with the defaults.
    await store.code_page(client, 7, 9, "m", 1, dim=2, rows=100, after=page.last())  # type: ignore[arg-type]
    after, params, settings = client.sent[-1]
    assert after == sql and "(" + store._AFTER_CODE + ")" in sql
    assert params["from_start"] is False
    assert (params["at_list"], params["at_doc"], params["at_version"], params["at_chunk"]) == (
        page.last()
    )
    assert settings is None
    assert await store.code_page(_Shard(), 7, 9, "m", 1, dim=2, rows=100, after=None) is None  # type: ignore[arg-type]


async def test_the_training_scans_keep_the_default_settings_and_the_mark_read_is_keyed() -> None:
    vec = (("vec", ch_stream.VECTOR),)
    client = _Shard(
        answers={"slice_rows": [{"model": "m", "generation": 0, "n": 12}]},
        streams={"training_sample": [_rowbinary(vec, 2, [{"vec": [3, -4]}, {"vec": [5, 6]}])]},
    )
    assert await store.slice_rows(client, 7, 9) == {("m", 0): 12}  # type: ignore[arg-type]
    drawn = await store.sample(client, 7, 9, "m", dim=2, rows=1, of=12, seed=4)  # type: ignore[arg-type]
    assert drawn.dtype == np.int8 and drawn.tolist() == [[3, -4]]
    client.streams |= {
        "uncoded_vectors": [_uncoded_keys([0])],
        "uncoded_page": _uncoded_vectors([0]),
    }
    [page] = [p async for p in store.uncoded(client, 7, 9, "m", 0, dim=2, rows=10)]  # type: ignore[arg-type]
    assert page.chunks.tolist() == [0]
    await store.layout(client, 7, 9, "m", 1)  # type: ignore[arg-type]
    await store.marks(client, 7, 9, [store.TRAINING])  # type: ignore[arg-type]
    by_marker = {sql.split("*/")[0].split("content:")[1]: s for sql, _, s in client.sent}
    # The uncoded keys' anti-join, a scan however long, has no time limit.
    assert by_marker == {
        "slice_rows ": None,
        "training_sample ": None,
        "uncoded_vectors ": {"max_execution_time": 0},
        "uncoded_page ": None,
        "centre_layout ": None,
        "slice_marks ": ch.SHARD_KEYED_READ,
    }
    _, params, _ = client.sent[1]
    assert (params["take"], params["of"], params["seed"]) == (1, 12, 4)


async def test_the_held_codes_are_read_by_key_with_the_keys_sent_as_a_table() -> None:
    key = (1 << 24, DOC_A, 5, 0)
    client = _Shard(
        answers={
            "held_codes": [
                {
                    "list": 1 << 24,
                    "doc_key_hex": DOC_A.hex(),
                    "content_version": 5,
                    "chunk": 0,
                    "ins_ms": 99,
                }
            ]
        }
    )
    assert await store.held_codes(client, 7, 9, "m", [key, (1 << 24, DOC_B, 6, 1)]) == {key: 99}  # type: ignore[arg-type]
    [table] = [e for e in client.external if e is not None]
    [wanted] = table.files
    assert wanted.name == "wanted" and wanted.fmt == "JSONEachRow"
    sent = [json.loads(line) for line in wanted.data.decode().splitlines()]
    assert sent[0] == {
        "list": 1 << 24,
        "doc_key_hex": DOC_A.hex(),
        "content_version": 5,
        "chunk": 0,
    }
    assert len(sent) == 2
    assert await store.held_codes(_Shard(), 7, 9, "m", []) == {}  # type: ignore[arg-type]


def test_a_relisted_row_keeps_its_group_index_and_ins_time() -> None:
    body = _rowbinary(store._CODE_PAGE_ROW, 2, _page_rows())
    rows = np.frombuffer(body, dtype=ch_stream.vector_layout(store._CODE_PAGE_ROW, 2))
    page = store.CodePage(
        rows["list"],
        [bytes(k) for k in rows["doc_key"]],
        rows["content_version"],
        rows["chunk"],
        rows["group_index"],
        rows["ins_ms"].astype(np.int64),
        rows["found"].astype(bool),
        rows["vec"].astype(np.int8),
    )
    row = store.relisted_row(7, 9, "m", page, 0, list_=2 << 24 | 5)
    assert row["list"] == 2 << 24 | 5 and row["group_index"] == 3
    assert row["ins_time"] == datetime(2023, 11, 14, 22, 13, 20, 123000, tzinfo=UTC)
    code = list(sign_code(np.asarray([1, -2], dtype=np.int8)))
    assert (row["doc_key"], row["content_version"], row["chunk"], row["code"]) == (
        DOC_A,
        5,
        0,
        code,
    )


def test_a_complete_row_records_the_lists_and_the_rows_trained_on() -> None:
    row = store.complete_row(7, 9, "m", 3, 28, 10_000)
    assert row == {
        "org_id": 7,
        "ns_id": 9,
        "model": "m",
        "generation": 3,
        "level": store.COMPLETE,
        "list": 28,
        "centre": [],
        "scale": 0.0,
        "rows": 10_000,
        "parent": 0,
        "complete": 1,
    }


def test_a_mark_rows_times_are_utc_and_a_clear_sends_the_marks_ins_time() -> None:
    names = {"org": "o", "namespace": "n"}
    nonce = UUID("33333333-3333-4333-8333-333333333333")
    fresh = store.mark_row(7, 9, names, store.TRAINING, nonce=nonce)
    # The server sets a new mark's `ins_time`, and its watermark is the column's default.
    assert "ins_time" not in fresh and "watermark" not in fresh
    assert fresh["nonce"] == nonce and fresh["cleared"] == 0
    at = datetime(2026, 1, 1, 12, 0, 0, 250000)
    cleared = store.mark_row(
        7, 9, names, store.TRAINING, watermark=at, nonce=nonce, cleared=True, ins_time=at
    )
    assert cleared["ins_time"] == at.replace(tzinfo=UTC) == cleared["watermark"]
    assert cleared["cleared"] == 1 and cleared["pass"] == store.TRAINING


async def test_a_training_deletes_the_rows_of_every_generation_but_one() -> None:
    client = _Shard()
    await store.delete_centres_but(client, 7, 9, "m", 2)  # type: ignore[arg-type]
    await store.delete_codes_but(client, 7, 9, "m", 2)  # type: ignore[arg-type]
    [(_, (centres, p1)), (_, (codes, p2))] = client.done
    assert centres.startswith("/* content:generation_delete */ DELETE FROM vector_centres")
    assert p1["generation"] == 2
    assert codes.startswith("/* content:generation_delete */ DELETE FROM vector_codes")
    assert (p2["first"], p2["last"]) == store.generation_range(2) == (2 << 24, (3 << 24) - 1)


async def test_a_recompute_inserts_its_centres_then_deletes_the_rows_they_replace() -> None:
    client = _Shard(answers={"centre_newest": [{"ins_ms": 1234}]})
    rows = [store.centre_row(7, 9, "m", 1, store.FINE, 1 << 24, [1, 2], 0.5, 3, parent=1 << 24)]
    await store.replace_centres(client, 7, 9, "m", 1, rows)  # type: ignore[arg-type]
    [(kind, (table, inserted)), (then, (sql, params))] = client.done
    assert (kind, table, inserted) == ("insert", "vector_centres", rows)
    assert then == "execute" and sql.startswith("/* content:centre_recompute */ DELETE")
    assert params["before"] == 1234 and params["generation"] == 1


def _uncoded_keys(chunks: list[int]) -> bytes:
    """The anti-join's rows of `chunks`, each in a document and an access group of its
    own, in content versions 5 and 6."""
    keys = np.zeros(len(chunks), dtype=store._UNCODED_KEY)
    for i, c in enumerate(chunks):
        keys[i] = (bytes([c]) * 16, 5 + c % 2, c, bytes([0x80 + c]) * 16)
    return keys.tobytes()


def _uncoded_vectors(chunks: list[int]) -> Callable[[Any], list[bytes]]:
    """A page's read of its vectors: the vector of each key it sends whose chunk is in
    `chunks`, by its place in the page, last key first (a join answers in no set order),
    in two pieces that end inside a row."""

    def answer(table: Any) -> list[bytes]:
        [wanted] = table.files
        assert (wanted.name, wanted.fmt) == ("wanted", "RowBinary")
        sent = np.frombuffer(wanted.data, dtype=store._UNCODED_WANTED)
        rows = [
            {"at": k["at"], "vec": [int(k["chunk"]), -int(k["chunk"])]}
            for k in sent[::-1]
            if k["chunk"] in chunks
        ]
        body = _rowbinary(store._UNCODED_PAGE_ROW, 2, rows)
        return [body[:7], body[7:]]

    return answer


async def test_the_uncoded_keys_are_read_whole_before_each_page_reads_its_vectors() -> None:
    keys = _uncoded_keys([0, 1, 2, 3, 4, 7, 8])
    # Chunks 2, 7 and 8 lost their vectors: a page's first key, a page's last, a whole page.
    client = _Shard(
        streams={
            # Chunks that end inside a row.
            "uncoded_vectors": [keys[:30], keys[30:200], keys[200:]],
            "uncoded_page": _uncoded_vectors([0, 1, 3, 4]),
        }
    )
    pages = store.uncoded(client, 7, 9, "m", 1, dim=2, rows=2)  # type: ignore[arg-type]
    first = await anext(pages)
    # The anti-join's response ended before the caller got its first page: coding a page
    # never keeps it waiting.
    assert client.streamed == [
        ("open", "uncoded_vectors"),
        ("closed", "uncoded_vectors"),
        ("open", "uncoded_page"),
        ("closed", "uncoded_page"),
    ]
    rest = [p async for p in pages]
    # A key whose vector is gone is left out, and a page left with none is skipped. Each
    # vector, in the order the read answers, keeps its own key's document, version and
    # group.
    assert [p.chunks.tolist() for p in [first, *rest]] == [[1, 0], [3], [4]]
    for page in [first, *rest]:
        chunks = page.chunks.tolist()
        assert page.doc_keys == [bytes([c]) * 16 for c in chunks]
        assert page.versions.tolist() == [5 + c % 2 for c in chunks]
        assert page.groups == [bytes([0x80 + c]) * 16 for c in chunks]
        assert page.values.dtype == np.int8
        assert page.values.tolist() == [[c, -c] for c in chunks]
    [(sql, params, settings), *reads] = client.sent
    assert sql.startswith("/* content:uncoded_vectors */") and "LIMIT {rows" not in sql
    # The scan reads keys alone, with no time limit.
    assert "vector" not in sql.split("*/")[1].split("FROM")[0]
    assert settings == {"max_execution_time": 0}
    assert (params["first"], params["last"]) == store.generation_range(1)
    # Each page reads its vectors by its own keys, sent as a table with each key's place.
    assert [r[0].split("*/")[0] for r in reads] == ["/* content:uncoded_page "] * 4
    assert {(r[1]["model"], r[1]["dim"], r[2]) for r in reads} == {("m", 2, None)}
    assert "(content_version, doc_key, chunk) IN (SELECT" in reads[0][0]
    tables = [e.files[0] for e in client.external[1:]]
    sent = [np.frombuffer(t.data, dtype=store._UNCODED_WANTED) for t in tables]
    assert [w["chunk"].tolist() for w in sent] == [[0, 1], [2, 3], [4, 7], [8]]
    assert [w["at"].tolist() for w in sent] == [[0, 1]] * 3 + [[0]]
    assert sent[0]["doc_key"].tolist() == [b"\x00" * 16, b"\x01" * 16]
    assert sent[0]["content_version"].tolist() == [5, 6]
    assert client.external[0] is None
    # The table's columns are the RowBinary rows it sends.
    columns = [c.split()[0] for c in store._UNCODED_WANTED_COLUMNS]
    assert {t.structure for t in tables} == {",".join(store._UNCODED_WANTED_COLUMNS)}
    assert columns == list(store._UNCODED_WANTED.names or ())
