"""`shard_segments.text_at` (docs/architecture/content-shards.md#segments): one keyed
statement on the namespace's shard names each version asked, or as many as the versions'
keys need, one key read takes the source keys its heads name, and the text is the join of
the version's opened segments; a version the shard does not hold, an erased head and a
deleted source key answer as missing. The shard and the Postgres key read are fakes;
tests/integration/test_shard_segments_pg.py runs them for real."""

from __future__ import annotations

import base64
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterable
from typing import Any

import pytest

from server.core import content_directory, pg
from server.core.ch_params import FIELD_BYTES, rendered_width
from server.core.content_directory import Entry, Resolution, ShardRange
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain import segments as sg
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.store import shard_segments, source_keys
from tests.unit.embedder_tokens import window_spec

ENTRY = Entry("acme", "team", 7, 11, (ShardRange(0, 0, 1),), "active", 1, 1)
VERSION = 1_700_000_000_000_000_000
TEXT = "The reading room opens at nine on weekdays and at ten on Saturdays. " * 20


class _Shard:
    """A content shard's `heads` and `segments`, answering the keyed read as its join does:
    every segment of each version asked, beside its newest head row."""

    def __init__(self) -> None:
        self.heads: dict[tuple[bytes, int], dict[str, Any]] = {}
        self.segments: list[dict[str, Any]] = []
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        assert (params["org_id"], params["ns_id"]) == (ENTRY.org_id, ENTRY.ns_id)
        asked = {(d, v) for v, _, _, d in params["keys"]}
        assert asked == set(params["versions"])
        out = []
        for s in self.segments:
            head = self.heads.get((s["doc_key"], s["content_version"]))
            if head is not None and (s["doc_key"], s["content_version"]) in asked:
                out.append({**s, "enc": base64.b64encode(s["enc"]).decode(), **head})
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


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[_Shard, _Keys]:
    shard, keys = _Shard(), _Keys()

    async def resolve(org: str, namespaces: list[str]) -> Resolution:
        return Resolution({n: ENTRY for n in namespaces if (org, n) == ("acme", "team")})

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(content_directory, "resolve", resolve)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(source_keys, "read_keys", keys.read_keys)
    return shard, keys


def _write(
    shard: _Shard, keys: _Keys, uri: str, text: str, *, key_no: int = 1, erased: bool = False
) -> None:
    """A version of `uri` as its writer stores it: its head row with its document key
    wrapped under source key `key_no`, and its sealed segments."""
    ref = ("team", cs.DIRECT, key_no)
    source_key = keys.held.setdefault(ref, cs.SourceKey(bytes([key_no]) * 32))
    wrap_key, _ = cs.subkeys(source_key)
    document_key = cs.new_document_key()
    doc = cs.doc_address(uri)
    wrapped = "" if erased else cs.wrap(wrap_key, document_key).hex().upper()
    shard.heads[doc, VERSION] = {"source_id": cs.DIRECT, "key_no": key_no, "wrapped_key": wrapped}
    found = sg.of_chunks(text, chunk_document(text, spec=window_spec(40)))
    for row in sg.seal(found, document_key, ENTRY.org_id, ENTRY.ns_id, doc, VERSION):
        shard.segments.append({**row, "doc_key": doc, "content_version": VERSION})


async def test_the_text_is_its_segments_join_from_one_statement_and_one_key_read(
    world: tuple[_Shard, _Keys],
) -> None:
    shard, keys = world
    _write(shard, keys, "doc://a", TEXT)
    _write(shard, keys, "doc://b", "Short.", key_no=2)
    got = await shard_segments.text_at(
        "acme",
        "team",
        {"doc://a": (VERSION, False), "doc://b": (VERSION, True)},
        ch=shard,  # type: ignore[arg-type]
    )
    assert got == {
        "doc://a": {"content": TEXT, "content_preview": TEXT.encode()[:220].decode()},
        "doc://b": {"content": "Short.", "content_preview": "Short."},
    }
    assert len(shard.sent) == 1 and keys.reads == 1
    sql, params = shard.sent[0]
    assert sorted(params["versions"]) == sorted(
        (cs.doc_address(u), VERSION) for u in ("doc://a", "doc://b")
    )
    assert "segments" in sql and "heads" in sql and "base64Encode(s.enc)" in sql


async def test_a_version_the_shard_lacks_an_erased_head_and_a_deleted_key_answer_as_missing(
    world: tuple[_Shard, _Keys],
) -> None:
    shard, keys = world
    _write(shard, keys, "doc://kept", "Kept text.")
    _write(shard, keys, "doc://erased", "Erased text.", erased=True)
    _write(shard, keys, "doc://unkeyed", "Unkeyed text.", key_no=3)
    del keys.held[("team", cs.DIRECT, 3)]
    asked = {u: (VERSION, False) for u in ("doc://kept", "doc://erased", "doc://unkeyed")}
    asked["doc://never"] = (VERSION, False)
    asked["doc://kept-later"] = (VERSION + 1, False)
    got = await shard_segments.text_at("acme", "team", asked, columns=("content",), ch=shard)  # type: ignore[arg-type]
    assert got == {"doc://kept": {"content": "Kept text."}}


async def test_more_versions_than_one_statement_carries_are_read_in_parts(
    world: tuple[_Shard, _Keys],
) -> None:
    """Each statement's version keys stay within one ClickHouse form field, and every
    version asked is read."""
    shard, keys = world
    uris = [f"doc://{i}" for i in range(2000)]
    for uri in uris:
        _write(shard, keys, uri, uri)
    got = await shard_segments.text_at(
        "acme",
        "team",
        dict.fromkeys(uris, (VERSION, False)),
        columns=("content",),
        ch=shard,  # type: ignore[arg-type]
    )
    assert got == {u: {"content": u} for u in uris}
    assert len(shard.sent) > 1 and keys.reads == 1
    for _, params in shard.sent:
        for name in ("versions", "keys"):
            assert sum(map(rendered_width, params[name])) + 2 <= FIELD_BYTES


async def test_another_orgs_or_an_unplaced_namespace_sends_no_statement(
    world: tuple[_Shard, _Keys],
) -> None:
    shard, keys = world
    _write(shard, keys, "doc://a", TEXT)
    for org, namespace in (("other", "team"), ("acme", "elsewhere")):
        got = await shard_segments.text_at(org, namespace, {"doc://a": (VERSION, False)}, ch=shard)  # type: ignore[arg-type]
        assert got == {}
    assert shard.sent == [] and keys.reads == 0


async def test_no_key_read_when_no_head_holds_a_key(world: tuple[_Shard, _Keys]) -> None:
    shard, keys = world
    _write(shard, keys, "doc://erased", "Erased text.", erased=True)
    assert (
        await shard_segments.text_at("acme", "team", {"doc://erased": (VERSION, False)}, ch=shard)
        == {}
    )  # type: ignore[arg-type]
    assert len(shard.sent) == 1 and keys.reads == 0


async def test_a_column_a_shard_does_not_hold_refuses() -> None:
    with pytest.raises(ValueError, match="description"):
        await shard_segments.text_at("acme", "team", {}, columns=("content", "description"))
