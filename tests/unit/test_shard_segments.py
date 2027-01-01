"""`shard_segments.text_at` over `shard_segments.versions_at`
(docs/architecture/content-shards.md#segments): one keyed statement on each shard that holds
the versions asked, or as many as the versions' keys need, one key read takes the source
keys its heads name, and the text is the join of the version's opened segments; the
description and change note are the head's sealed metadata, and the hidden-text columns
the passages its segments carry; a version the shard does not hold, an erased head, a
deleted source key and a version missing a segment answer as missing, to a preview too. A
preview alone opens only the segments it is in. The shards and the Postgres key read are
fakes; tests/integration/test_shard_segments_pg.py runs them for real."""

from __future__ import annotations

import base64
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import content_directory, pg
from server.core.ch_params import FIELD_BYTES, rendered_width
from server.core.content_directory import Entry, Resolution, ShardRange
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain import segments as sg
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.hidden_text import HiddenSpan, passage_sha256, spans_json
from server.knowledge.domain.sealed_documents import PREVIEW_BYTES
from server.knowledge.store import shard_segments, source_keys
from tests.unit.embedder_tokens import window_spec

ENTRY = Entry("acme", "team", 7, 11, (ShardRange(0, 0, 1),), "active", 1, 1)
# A namespace spread over two shards: writer bucket 0 on shard 1, bucket 1 on shard 2.
SPREAD = Entry("acme", "spread", 7, 12, (ShardRange(0, 0, 1), ShardRange(1, 1, 2)), "active", 1, 2)
VERSION = 1_700_000_000_000_000_000
TEXT = "The reading room opens at nine on weekdays and at ten on Saturdays. " * 20


@dataclass
class _Shard:
    """A content shard's `heads` and `segments`, answering the keyed read as its statement
    does: the segments of each version asked that start before `before` (and chunk 0), each
    row once, beside its version's newest head row and how many distinct chunks of the
    version the shard holds."""

    heads: dict[tuple[int, bytes, int], dict[str, Any]] = field(default_factory=dict)
    segments: list[dict[str, Any]] = field(default_factory=list)
    sent: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "held_keys_open" in sql:
            return []  # no legal hold keeps a document key here
        self.sent.append((sql, params))
        ns_id, asked = params["ns_id"], set(params["versions"])
        assert params["org_id"] == ENTRY.org_id
        held: dict[tuple[bytes, int], set[int]] = {}
        for s in self.segments:
            if s["ns_id"] == ns_id:
                held.setdefault((s["doc_key"], s["content_version"]), set()).add(s["chunk"])
        out, seen = [], set()
        for s in self.segments:
            at = (s["doc_key"], s["content_version"])
            head = self.heads.get((ns_id, *at))
            once = (*at, s["chunk"])
            if (
                s["ns_id"] == ns_id
                and head is not None
                and at in asked
                and once not in seen
                and (s["chunk"] == 0 or s["window_start"] < params["before"])
            ):
                seen.add(once)
                enc = base64.b64encode(s["enc"]).decode()
                row = {**s, "enc": enc, **head, "held": len(held[at])}
                # Chunk 0's row alone carries it, and only a statement that reads it.
                if s["chunk"] or "argMax(enc, head_version)" not in sql:
                    row["head_enc"] = ""
                out.append(row)
        return out


class _Keys:
    """The source keys Postgres holds, by number, read as `source_keys.read_keys` reads."""

    def __init__(self) -> None:
        self.held: dict[tuple[str, uuid.UUID, int], cs.SourceKey] = {}
        self.reads = 0

    async def read_keys(
        self, conn: Any, org: str, refs: Iterable[tuple[str, uuid.UUID, int]]
    ) -> dict[tuple[str, uuid.UUID, int], cs.SourceKey]:
        self.reads += 1
        assert org == ENTRY.org
        return {r: self.held[r] for r in refs if r in self.held}


@dataclass
class _World:
    shards: dict[int, _Shard]
    keys: _Keys

    @property
    def sent(self) -> list[tuple[str, dict[str, Any]]]:
        return [s for shard in self.shards.values() for s in shard.sent]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    found = _World({1: _Shard(), 2: _Shard()}, _Keys())
    entries = {e.namespace: e for e in (ENTRY, SPREAD)}

    async def resolve(org: str, namespaces: list[str]) -> Resolution:
        return Resolution({n: entries[n] for n in namespaces if org == "acme" and n in entries})

    async def client(shard: int) -> _Shard:
        return found.shards[shard]

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(content_directory, "resolve", resolve)
    monkeypatch.setattr(content_directory, "search_client", client)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(source_keys, "read_keys", found.keys.read_keys)
    return found


def _write(
    world: _World,
    uri: str,
    text: str,
    *,
    entry: Entry = ENTRY,
    key_no: int = 1,
    erased: bool = False,
    sealed: dict[str, Any] | None = None,
    hidden: tuple[HiddenSpan, ...] = (),
    shown: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """A version of `uri` as its writer stores it on the shard its bucket names: its head
    row with its document key wrapped under source key `key_no`, its `sealed` metadata and
    the passages of `hidden` it shows (`shown`, by hash), and its sealed segments, which
    carry `hidden`. The segment rows."""
    ref = (entry.namespace, cs.DIRECT, key_no)
    source_key = world.keys.held.setdefault(ref, cs.SourceKey(bytes([key_no]) * 32))
    wrap_key, _ = cs.subkeys(source_key)
    document_key = cs.new_document_key()
    doc = cs.doc_address(uri)
    shard = world.shards[entry.shard_of(doc)]
    wrapped = "" if erased else cs.wrap(wrap_key, document_key).hex().upper()
    enc = ""
    if sealed:
        enc = cs.seal(
            sealed, document_key, cs.place("heads", "enc", entry.org_id, entry.ns_id, doc, VERSION)
        )
    head = {
        "source_id": cs.DIRECT,
        "key_no": key_no,
        "wrapped_key": wrapped,
        "head_enc": enc,
        "hidden_checked": 1 if hidden else 0,
        "visible": [sg.passage_id(p) for p in shown],
        "reviewed": [],
    }
    shard.heads[entry.ns_id, doc, VERSION] = head
    found = sg.of_chunks(text, chunk_document(text, spec=window_spec(40)), hidden=hidden)
    ids = {"ns_id": entry.ns_id, "doc_key": doc, "content_version": VERSION}
    rows = [
        {**row, **ids}
        for row in sg.seal(found, document_key, entry.org_id, entry.ns_id, doc, VERSION)
    ]
    shard.segments += rows
    return rows


async def test_the_text_is_its_segments_join_from_one_statement_and_one_key_read(
    world: _World,
) -> None:
    _write(world, "doc://a", TEXT)
    _write(world, "doc://b", "Short.", key_no=2)
    got = await shard_segments.text_at(
        "acme",
        "team",
        {"doc://a": (VERSION, False), "doc://b": (VERSION, True)},
        columns=("content", "content_preview"),
    )
    assert got == {
        "doc://a": {"content": TEXT, "content_preview": TEXT.encode()[:220].decode()},
        "doc://b": {"content": "Short.", "content_preview": "Short."},
    }
    assert len(world.sent) == 1 and world.keys.reads == 1
    sql, params = world.sent[0]
    assert sorted(params["versions"]) == sorted(
        (cs.doc_address(u), VERSION) for u in ("doc://a", "doc://b")
    )
    assert "segments" in sql and "heads" in sql and "base64Encode(s.enc)" in sql


async def test_a_version_the_shard_lacks_an_erased_head_and_a_deleted_key_answer_as_missing(
    world: _World,
) -> None:
    _write(world, "doc://kept", "Kept text.")
    _write(world, "doc://erased", "Erased text.", erased=True)
    _write(world, "doc://unkeyed", "Unkeyed text.", key_no=3)
    del world.keys.held[("team", cs.DIRECT, 3)]
    asked = {u: (VERSION, False) for u in ("doc://kept", "doc://erased", "doc://unkeyed")}
    asked["doc://never"] = (VERSION, False)
    asked["doc://kept-later"] = (VERSION + 1, False)
    got = await shard_segments.text_at("acme", "team", asked, columns=("content",))
    assert got == {"doc://kept": {"content": "Kept text."}}


async def test_a_version_missing_a_segment_answers_as_missing_and_a_row_stored_twice_reads_once(
    world: _World,
) -> None:
    """A version its write left short is left out and its neighbours on the page are read,
    by a preview too, which does not open the missing row; a row inserted again is read once
    (`LIMIT 1 BY`)."""
    short = _write(world, "doc://short", TEXT)
    tail = _write(world, "doc://tail", TEXT)
    twice = _write(world, "doc://twice", TEXT)
    assert len(short) > 2 and tail[-1]["window_start"] >= PREVIEW_BYTES
    shard = world.shards[1]
    shard.segments.remove(short[1])
    shard.segments.remove(tail[-1])
    shard.segments.append(dict(twice[1]))
    asked = {u: (VERSION, False) for u in ("doc://short", "doc://tail", "doc://twice")}
    got = await shard_segments.text_at("acme", "team", asked, columns=("content",))
    assert got == {"doc://twice": {"content": TEXT}}
    preview = await shard_segments.text_at("acme", "team", asked, columns=("content_preview",))
    assert preview == {"doc://twice": {"content_preview": TEXT.encode()[:PREVIEW_BYTES].decode()}}
    sql = world.sent[0][0]
    assert "LIMIT 1 BY s.doc_key, s.content_version, s.chunk" in sql
    assert "uniqExact(chunk) AS held" in sql


async def test_a_preview_alone_opens_only_the_segments_its_bytes_are_in(
    world: _World,
) -> None:
    rows = _write(world, "doc://a", TEXT)
    _write(world, "doc://b", "Short.")
    opened: list[int] = []
    real = sg.opened

    def counted(found: Any, *args: Any) -> list[sg.Segment]:
        opened.append(len(found))
        return real(found, *args)

    asked = {u: (VERSION, False) for u in ("doc://a", "doc://b")}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sg, "opened", counted)
        got = await shard_segments.text_at("acme", "team", asked, columns=("content_preview",))
    assert got == {
        "doc://a": {"content_preview": TEXT.encode()[:PREVIEW_BYTES].decode()},
        "doc://b": {"content_preview": "Short."},
    }
    assert world.sent[0][1]["before"] == PREVIEW_BYTES
    needed = [r for r in rows if r["chunk"] == 0 or r["window_start"] < PREVIEW_BYTES]
    assert sorted(opened) == [1, len(needed)] and len(needed) < len(rows)


async def test_a_lone_surrogate_reads_back_and_its_preview_replaces_it(world: _World) -> None:
    """Text kept in base64 may hold a lone surrogate: the text keeps it, and the preview cuts
    the UTF-8 bytes as the preview of such text does."""
    text = "A lone \ud800 half of a pair."
    _write(world, "doc://s", text)
    asked = {"doc://s": (VERSION, False)}
    assert await shard_segments.text_at("acme", "team", asked, columns=("content",)) == {
        "doc://s": {"content": text}
    }
    got = await shard_segments.text_at("acme", "team", asked, columns=("content_preview",))
    expected = text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    assert got == {"doc://s": {"content_preview": expected}} and "\ud800" not in expected


async def test_a_namespace_over_two_shards_takes_one_statement_on_each(world: _World) -> None:
    uris = [f"doc://{i}" for i in range(40)]
    for uri in uris:
        _write(world, uri, f"{uri} {TEXT}", entry=SPREAD)
    placed = {u: SPREAD.shard_of(cs.doc_address(u)) for u in uris}
    assert set(placed.values()) == {1, 2}
    got = await shard_segments.text_at(
        "acme", "spread", dict.fromkeys(uris, (VERSION, False)), columns=("content",)
    )
    assert got == {u: {"content": f"{u} {TEXT}"} for u in uris}
    assert [len(world.shards[s].sent) for s in (1, 2)] == [1, 1] and world.keys.reads == 1
    for s in (1, 2):
        asked = world.shards[s].sent[0][1]["versions"]
        assert sorted(asked) == sorted((cs.doc_address(u), VERSION) for u in uris if placed[u] == s)


async def test_more_versions_than_one_statement_carries_are_read_in_parts(
    world: _World,
) -> None:
    """Each statement's version keys stay within one ClickHouse form field, and every
    version asked is read."""
    uris = [f"doc://{i}" for i in range(2000)]
    for uri in uris:
        _write(world, uri, uri)
    got = await shard_segments.text_at(
        "acme", "team", dict.fromkeys(uris, (VERSION, False)), columns=("content",)
    )
    assert got == {u: {"content": u} for u in uris}
    assert len(world.sent) > 1 and world.keys.reads == 1
    for _, params in world.sent:
        assert sum(map(rendered_width, params["versions"])) + 2 <= FIELD_BYTES


async def test_another_orgs_or_an_unplaced_namespace_sends_no_statement(world: _World) -> None:
    _write(world, "doc://a", TEXT)
    for org, namespace in (("other", "team"), ("acme", "elsewhere")):
        assert await shard_segments.text_at(org, namespace, {"doc://a": (VERSION, False)}) == {}
    assert world.sent == [] and world.keys.reads == 0


async def test_no_key_read_when_no_head_holds_a_key(world: _World) -> None:
    _write(world, "doc://erased", "Erased text.", erased=True)
    assert await shard_segments.text_at("acme", "team", {"doc://erased": (VERSION, False)}) == {}
    assert len(world.sent) == 1 and world.keys.reads == 0


async def test_a_column_that_is_not_text_refuses() -> None:
    with pytest.raises(ValueError, match="title"):
        await shard_segments.text_at("acme", "team", {}, columns=("content", "title"))


async def test_the_head_and_the_segments_answer_every_text_column(world: _World) -> None:
    """The description and change note open from the head's sealed metadata, the hidden
    passages are the ones the segments carry, as a write stores them, and the passages the
    head shows are named by hash; the sealed metadata alone opens chunk 0's row alone."""
    secret = "the vault code is 1234"
    text = f"{TEXT}{secret} and more words after it."
    start = text.index(secret)
    span = HiddenSpan(passage_sha256(secret), "secret", "", start, start + len(secret))
    meta = {"description": "what it is", "change_note": "renamed", "format": "md"}
    _write(world, "doc://h", text, sealed=meta, hidden=(span,), shown=(span.passage_sha256,))
    _write(world, "doc://plain", "Short.")
    asked = {u: (VERSION, False) for u in ("doc://h", "doc://plain")}
    got = await shard_segments.text_at("acme", "team", asked)
    assert got["doc://h"] == {
        "content": text,
        "description": "what it is",
        "hidden_json": spans_json([span], checked=True),
        "hidden_visible": [span.passage_sha256],
        "hidden_reviewed": [],
        "change_note": "renamed",
        "content_preview": text.encode()[:PREVIEW_BYTES].decode(),
    }
    assert got["doc://plain"] == {
        "content": "Short.",
        "description": "",
        "hidden_json": "",
        "hidden_visible": [],
        "hidden_reviewed": [],
        "change_note": "",
        "content_preview": "Short.",
    }
    world.shards[1].sent.clear()
    notes = await shard_segments.text_at(
        "acme", "team", asked, columns=("description", "change_note")
    )
    assert notes == {
        "doc://h": {"description": "what it is", "change_note": "renamed"},
        "doc://plain": {"description": "", "change_note": ""},
    }
    assert world.sent[0][1]["before"] == 0


async def test_a_read_of_no_sealed_column_reads_no_head_metadata(world: _World) -> None:
    """Only a read of the description, the change note or main's row reads the head's
    sealed metadata: every other read selects '' in its place."""
    _write(world, "doc://h", TEXT, sealed={"description": "what it is"})
    asked = {"doc://h": (VERSION, False)}
    reads = {
        ("content",): False,
        ("content_preview", "hidden_json"): False,
        ("description",): True,
        ("change_note", "content"): True,
    }
    for columns, sealed in reads.items():
        sent = len(world.sent)
        await shard_segments.text_at("acme", "team", asked, columns=columns)
        [(sql, _)] = world.sent[sent:]
        assert ("argMax(enc, head_version)" in sql) is sealed, columns
        assert ("'' AS head_enc" in sql) is not sealed, columns
    sent = len(world.sent)
    await shard_segments.text_at("acme", "team", asked, columns=("content",), metadata=True)
    assert "argMax(enc, head_version)" in world.sent[sent][0]
