"""A content namespace's writer (server/knowledge/app/content_writer.py) without stores: the
head version, step 1's and step 2's refusals, the batch's order and rows, the lease's
waits, renewal and re-check, the closing of a batch that did not land, unanswered sends,
the batch log's insert, the lease check of each of its attempts and its service check, the
placement guard, forwarding and handover through the writer listener, the forwarding
codec, the vectors the embedder returns and a change of a namespace's bucket count.
tests/integration/test_content_writers_pg.py runs the writer on Postgres and ClickHouse."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import gc
import hashlib
import itertools
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import httpx
import numpy as np
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server import boot
from server.core import (
    ch,
    content_directory,
    content_placement,
    embed_controls,
    leases,
    org_quota,
    org_registry,
    pg,
    rmt_carry,
)
from server.core.content_directory import Entry as Directory
from server.core.content_directory import Resolution, ShardRange
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    ErasureRunningError,
    LoomServerError,
    NamespaceRestoring,
    OverloadedError,
)
from server.core.vectors.prefix import CONTENT_DIMS
from server.erasure.app import saga, saga_steps
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import content_quotas, org_lists, writer_client, writer_listener
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain import content_postings as cp
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import (
    GROUP_ZERO,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    Group,
    IndexesExhausted,
    Member,
    index_range,
    namespace_group,
)
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import (
    DIRECT,
    DocumentKey,
    SealBroken,
    SourceKey,
    SpeakerKey,
    doc_address,
    lookup_key_hmacs,
    place,
    subkeys,
    unseal,
    unwrap,
    wrap,
)
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan
from server.knowledge.domain.legal_holds import (
    MAX_ACTIVE_HOLDS,
    HeldSet,
    held_set_in,
    hold_from_row,
)
from server.knowledge.domain.segments import Segment
from server.knowledge.store import batch_logs, shard_holds, shard_writes, source_keys
from server.knowledge.store import vector_codes as code_store
from server.knowledge.store.content_vectors import unembedded_metric
from server.observability import metrics
from server.settings import settings
from tests.unit.claims_fake import FakeLeaseRows

NS_ID = 11
DIRECTORY = Directory(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=NS_ID,
    shards=(ShardRange(0, 0, 1),),
    state="active",
    generation=3,
    writer_buckets=1,
    models=("m",),
)
# The namespace with two writer buckets, both on shard 1.
TWO = Directory(**{**DIRECTORY.__dict__, "shards": (ShardRange(0, 1, 1),), "writer_buckets": 2})
URI = "doc://a"
KEY = doc_address(URI)
GROUP = namespace_group(NS_ID, DIRECT)
HOLDER_ADDRESS = "10.0.0.2:7001"


def _segment(text: str = "quarterly numbers went up") -> Segment:
    return Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)


def _write(uri: str = URI, *, over: Read | None = None, **extra: Any) -> Entry:
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
        revision=extra.pop("revision", 1),
        content_sha256=extra.pop("content_sha256", "h1"),
        **extra,
    )


def _head(version: int, at: int, state: str = "live", *, uri: str = URI, **row: Any) -> StoredHead:
    values: dict[str, Any] = {
        "doc_key": doc_address(uri),
        "content_version": version,
        "head_version": at,
        "state": state,
        "org": "acme",
        "namespace": "team",
        "writer_bucket": 0,
        "source_uri": uri,
        "source_id": DIRECT,
        "access_group": GROUP.id,
        "revision": row.pop("revision", 1),
        "content_sha256": row.pop("content_sha256", "h1"),
        "erased_hashes": row.pop("erased_hashes", []),
        "tags": row.pop("tags", []),
        "wrapped_key": row.pop("wrapped_key", b""),
        "key_no": 1,
        "enc": "",
        **row,
    }
    return cb.stored_head(values)


def _head_row(version: int, state: str) -> dict[str, Any]:
    """A head row of `URI` as a batch inserts it."""
    keys = {"org_id": 7, "ns_id": NS_ID, "doc_key": KEY, "head_version": 0, "org": "acme"}
    return cb.head_row(
        {
            **keys,
            "content_version": version,
            "state": state,
            "namespace": "team",
            "writer_bucket": 0,
            "source_uri": URI,
            "access_group": GROUP.id,
        }
    )


@pytest.fixture(autouse=True)
def org_codes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The org holds no IVF lists and no org check starts, unless a case says so: the org
    lists' own cases are in test_org_lists.py. The chunks each batch asked org rows for."""
    asked: list[Any] = []

    async def code_rows(org_id: int, ns_id: int, chunks: Any) -> list[dict[str, Any]]:
        asked.append(list(chunks))
        return []

    monkeypatch.setattr(org_lists, "code_rows", code_rows)
    monkeypatch.setattr(org_lists, "start_check", lambda entry: None)
    return asked


@pytest.fixture(autouse=True)
def writers(monkeypatch: pytest.MonkeyPatch) -> cw._Writers:
    """This process's writers, fresh for each test, with a listener address."""
    w = cw._Writers(pod_address="10.0.0.1:7001")
    monkeypatch.setattr(cw, "_writers", w)
    return w


# -- the head version ---------------------------------------------------------------------


def test_a_head_version_is_the_epoch_above_the_batch_and_orders_by_both() -> None:
    v = cb.head_version(3, 9)
    assert (cb.epoch_of(v), cb.batch_of(v)) == (3, 9)
    assert cb.head_version(3, cb.LAST_BATCH) < cb.head_version(4, 0) < cb.head_version(4, 1)
    with pytest.raises(ValueError):
        cb.head_version(1, cb.LAST_BATCH + 1)


def test_a_new_version_is_past_the_clock_and_the_version_it_read() -> None:
    assert cb.version_past(10, now_ns=5) == 11
    assert cb.version_past(10, now_ns=50) == 50


# -- step 1 and step 2 ----------------------------------------------------------------------


def test_step_one_refuses_an_erased_read_a_moved_head_and_a_stale_revision_each_apart() -> None:
    live = _head(100, cb.head_version(1, 1))
    read = Read(100, cb.head_version(1, 1))
    erased = _head(90, cb.head_version(1, 2), "erased", content_sha256="gone")
    other = doc_address("doc://b")
    built = _head(5, 1, "erased", uri="doc://b")
    cases = [
        (_write(over=read), [live], None),
        (_write(over=read, content_sha256="gone"), [live, erased], Refusal.ERASED),
        (_write(over=read, built_from=((other, 5),)), [live, built], Refusal.ERASED),
        (_write(over=Read(100, cb.head_version(1, 0))), [live], Refusal.MOVED),
        (_write(over=read, expected_revision=4), [live], Refusal.CONFLICT),
        (_write(over=read, expected_revision=1), [live], None),
    ]
    for entry, heads, refusal in cases:
        assert cb.check([entry], heads) == [refusal]


def test_a_write_built_on_a_version_an_erasure_ended_is_refused_as_erased() -> None:
    ended = _head(100, cb.head_version(2, 1), "erased")
    assert cb.check([_write(over=Read(100, cb.head_version(1, 1)))], [ended]) == [Refusal.ERASED]


def test_two_writes_over_one_head_commit_once_and_an_erasure_step_is_never_moved() -> None:
    live = _head(100, cb.head_version(1, 1))
    read = Read(100, cb.head_version(1, 1))
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    absent = Entry(URI, Op.DELETE, content_version=55)
    found = cb.check([_write(over=read), _write(over=read), erase, absent], [live])
    assert found == [None, Refusal.MOVED, None, Refusal.ABSENT]


def test_a_head_change_acts_only_on_the_head_it_read() -> None:
    # V2 superseded V1 in one head version. A head change of V1 built on V2's head would
    # write a row above V2's and replace it as the document's head.
    hv = cb.head_version(1, 2)
    heads = [_head(100, hv, "superseded"), _head(200, hv)]
    head = Read(200, hv)
    for op in (Op.METADATA, Op.DELETE, Op.RESTORE, Op.TAKE_BACK):
        assert cb.check([Entry(URI, op, over=head, content_version=200)], heads) == [None], op
        assert cb.check([Entry(URI, op, over=head, content_version=100)], heads) == [
            Refusal.MOVED
        ], op
    # An erasure step acts on any version with a head.
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    assert cb.check([erase], heads) == [None]


def test_a_scrub_is_an_erasure_steps_entry_that_sets_person_columns_alone() -> None:
    named = {"published_by": ERASED}
    assert Entry(URI, Op.SCRUB, content_version=100, head=named, erasure=True).erasure
    bad = [
        {"op": Op.SCRUB, "head": named},  # not marked as an erasure step's
        {"op": Op.SCRUB, "erasure": True},  # names no column
        {"op": Op.SCRUB, "head": {**named, "title": "t"}, "erasure": True},
        {"op": Op.METADATA, "head": named, "erasure": True},
    ]
    for fields in bad:
        with pytest.raises(ValueError):
            Entry(URI, content_version=100, **fields)


def test_an_erasure_of_an_older_version_leaves_the_head_where_readers_take_it() -> None:
    live = _head(200, cb.head_version(1, 1), revision=2, content_sha256="h2")
    erased = _head(100, cb.head_version(2, 1), "erased")
    assert cb.current([live, erased]) == live
    over = Read(200, cb.head_version(1, 1))
    assert cb.check([_write(over=over, revision=3, content_sha256="h3")], [live, erased]) == [None]


def test_an_erased_document_has_no_head_and_takes_any_write_but_the_erased_one() -> None:
    # No read serves the erased head: a write after the erasure reads no head.
    erased = _head(100, cb.head_version(2, 1), "erased", revision=4, content_sha256="gone")
    assert cb.current([erased]) is None
    found = cb.check(
        [
            _write(revision=5, content_sha256="new"),
            _write("doc://b", revision=4, content_sha256="other"),
        ],
        [erased],
    )
    assert found == [None, None]
    for same in ({"revision": 4, "content_sha256": "new"}, {"content_sha256": "gone"}):
        assert cb.check([_write(**same)], [erased]) == [Refusal.ERASED]
    # A write built on the erased version, read before the erasure or after, is refused.
    for at in (cb.head_version(1, 1), cb.head_version(2, 1)):
        assert cb.check([_write(over=Read(100, at), revision=5)], [erased]) == [Refusal.ERASED]


def test_a_head_change_of_an_erased_version_is_refused_as_erased() -> None:
    # Even over the erased head itself, which no read gives.
    erased = _head(100, cb.head_version(2, 1), "erased", revision=0, content_sha256="")
    over = Read(100, cb.head_version(2, 1))
    changes = [
        Entry(URI, Op.DELETE, over=over, content_version=100),
        Entry(URI, Op.RESTORE, over=over, content_version=100),
        Entry(URI, Op.METADATA, over=over, content_version=100, head={"title": "t"}),
    ]
    for change in changes:
        assert cb.check([change], [erased]) == [Refusal.ERASED]
    # An older erased version under a newer live head: a restore would make it live again.
    live = _head(200, cb.head_version(3, 1), revision=2, content_sha256="h2")
    restore = Entry(URI, Op.RESTORE, over=Read(200, cb.head_version(3, 1)), content_version=100)
    assert cb.check([restore], [erased, live]) == [Refusal.ERASED]


def test_a_withdrawn_head_is_never_the_documents_head_nor_a_version_to_act_on() -> None:
    # V2's batch did not land: the take closed it with a `withdrawn` head above V1's.
    live = _head(100, cb.head_version(1, 1), tags=["source:crm"])
    withdrawn = _head(200, cb.head_version(2, 0), "withdrawn")
    heads = [live, withdrawn]
    assert cb.current(heads) == live
    over = Read(100, cb.head_version(1, 1))
    assert cb.check([_write(over=over)], heads) == [None]
    assert cb.check([_write(over=Read(200, cb.head_version(2, 0)))], heads) == [Refusal.MOVED]
    restore = Entry(URI, Op.RESTORE, over=over, content_version=200)
    erase = Entry(URI, Op.ERASE, content_version=200, erasure=True)
    scrub = Entry(URI, Op.SCRUB, content_version=200, head={"published_by": ERASED}, erasure=True)
    assert cb.check([restore, erase, scrub], heads) == [Refusal.ABSENT, None, None]
    # The hold check reads the acknowledged head's tags, not the withdrawn version's.
    delete = Entry(URI, Op.DELETE, over=over, content_version=100)
    assert cb.held(delete, heads, _holds(("source", "crm"))) is Refusal.HELD
    assert cb.current([withdrawn]) is None


def test_a_take_back_leaves_its_document_with_no_head() -> None:
    # V2 superseded V1 in one head version, then its writer took V2 back.
    superseded = _head(100, cb.head_version(1, 2), "superseded")
    taken_back = _head(200, cb.head_version(1, 3), cb.TAKEN_BACK)
    heads = [superseded, taken_back]
    assert cb.current(heads) is None
    assert cb.check([_write()], heads) == [None]
    assert cb.check([_write(over=Read(100, cb.head_version(1, 2)))], heads) == [Refusal.MOVED]
    # A head change of V1 that read no head is refused too: a RESTORE would head V1 again.
    for op in (Op.METADATA, Op.DELETE, Op.RESTORE, Op.TAKE_BACK):
        assert cb.check([Entry(URI, op, content_version=100)], heads) == [Refusal.MOVED], op
    # Only an erasure step acts on the version taken back.
    over = Read(200, cb.head_version(1, 2))
    acts = [
        Entry(URI, Op.METADATA, over=over, content_version=200, head={"title": "t"}),
        Entry(URI, Op.DELETE, over=over, content_version=200),
        Entry(URI, Op.RESTORE, over=over, content_version=200),
        Entry(URI, Op.TAKE_BACK, over=over, content_version=200),
    ]
    assert cb.check(acts, heads) == [Refusal.ABSENT] * len(acts)
    erase = Entry(URI, Op.ERASE, content_version=200, erasure=True)
    assert cb.check([erase], heads) == [None]
    # A write after it heads the document again.
    written = _head(300, cb.head_version(1, 4))
    assert cb.current([*heads, written]) == written
    # Erased, the version taken back still leaves the document with no head: a write that
    # read none lands, but for the erased revision or hash.
    erased = _head(200, cb.head_version(1, 4), "erased", revision=2, content_sha256="gone")
    assert cb.current([superseded, erased]) is None
    assert cb.check([_write()], [superseded, erased]) == [None]
    assert cb.check([_write(revision=2)], [superseded, erased]) == [Refusal.ERASED]


def _holds(*targets: tuple[str, str], namespace: str = "team") -> HeldSet:
    return held_set_in(namespace, [hold_from_row(_hold_row(*targets, namespace=namespace))])


def _hold_row(*targets: tuple[str, str], namespace: str = "team") -> dict[str, Any]:
    at = datetime(2026, 1, 1)
    return {
        "org": "acme",
        "namespace": namespace,
        "hold_no": 1,
        "state": "active",
        "reason": "matter",
        "targets": [(k, v, "") for k, v in targets],
        "placed_by": "a",
        "placed_at": at,
        "updated_by": "a",
        "updated_at": at,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 1,
    }


def test_a_carry_writes_rows_alone_for_a_version_with_any_head_row() -> None:
    """A carry of a hold's rows names a stored version whatever its newest head's state, a
    withdrawn one included, moves no head and deletes nothing, so neither step refuses it
    but for a version with no head row; it carries rows, and nothing else."""
    rows = {"hold_waits": ({"hold": 1},)}
    carry = Entry(URI, Op.CARRY, content_version=100, rows=rows)
    withdrawn = [_head(100, cb.head_version(1, 1), cb.WITHDRAWN)]
    assert cb.check([carry, _write(over=None)], withdrawn) == [None, None]
    assert cb.check([replace(carry, content_version=99)], withdrawn) == [Refusal.ABSENT]
    assert cb.held(carry, [_head(100, cb.head_version(1, 1))], None) is None
    with pytest.raises(ValueError, match="a carry writes rows"):
        Entry(URI, Op.CARRY, content_version=100)
    with pytest.raises(ValueError, match="a carry writes rows"):
        Entry(URI, Op.CARRY, content_version=100, rows=rows, head={"title": "t"})
    with pytest.raises(ValueError, match="names the content version"):
        Entry(URI, Op.CARRY, rows=rows)
    assert cb.entry_from_wire(cb.entry_to_wire(carry)) == carry


def test_step_two_refuses_a_held_deletion_a_dropped_held_tag_and_any_deletion_unread() -> None:
    tagged = [_head(100, 1, tags=["source:crm"])]
    delete = Entry(URI, Op.DELETE, content_version=100)
    untag = Entry(URI, Op.METADATA, content_version=100, head={"tags": ["x"]})
    keep = Entry(URI, Op.METADATA, content_version=100, head={"tags": ["source:crm", "x"]})
    title = Entry(URI, Op.METADATA, content_version=100, head={"title": "kept tags"})
    by_source = _holds(("source", "crm"))
    assert cb.held(delete, tagged, by_source) is Refusal.HELD
    assert cb.held(untag, tagged, by_source) is Refusal.HELD
    assert cb.held(keep, tagged, by_source) is None
    assert cb.held(title, tagged, by_source) is None
    assert cb.held(delete, tagged, _holds(("document", URI))) is Refusal.HELD
    assert cb.held(delete, tagged, _holds(("source", "other"))) is None
    assert cb.held(delete, tagged, None) is Refusal.HOLDS_UNREADABLE
    assert cb.held(keep, tagged, None) is None
    # A mirror reads its namespace's holds projected: their source targets alone.
    mirror = "acl-" + "0" * 24
    assert cb.held(delete, tagged, _holds(("document", URI), namespace=mirror)) is None
    assert cb.held(delete, tagged, _holds(("source", "crm"), namespace=mirror)) is Refusal.HELD
    # An erasure step and a take-back are not a caller's deletion.
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    assert cb.held(erase, tagged, None) is None


def test_a_write_that_names_no_tags_drops_a_held_tag_as_one_that_names_others() -> None:
    tagged = [_head(100, 1, tags=["source:crm"])]
    by_source = _holds(("source", "crm"))
    assert cb.held(_write(head={"tags": ["x"]}), tagged, by_source) is Refusal.HELD
    assert cb.held(_write(), tagged, by_source) is Refusal.HELD
    assert cb.held(_write(head={"tags": ["source:crm"]}), tagged, by_source) is None


# -- the batch log's payload and the forwarding codec ---------------------------------------


def _forwarded_write() -> Entry:
    """A write whose segment sets every field but the context, which a forwarded write
    carries apart, to a value other than its default."""
    span = HiddenSpan(
        passage_sha256="a" * 64, reason="markup_comment", place="body", start=0, end=9
    )
    segment = Segment(
        chunk=1,
        chunk_count=2,
        window_start=4,
        window_end=30,
        text="numbers went up",
        path=("Plan", "Numbers"),
        speakers=("ann",),
        blanks=((0, 3),),
        hidden=1,
        hidden_reason="markup_comment",
        hidden_passage=7,
        spans=(span,),
        depth=2,
        section_idx=3,
        noise=True,
        keys=("sql:orders",),
    )
    entry = _write(
        over=Read(1, 2),
        built_from=((KEY, 1),),
        head={"title": "t", "tags": ["a"]},
        sync=({"entry": "e"},),
        rows={"hold_waits": ({"hold": 1, "erasure": DIRECT},)},
        retiring=1,
    )
    return replace(entry, segments=(segment,))


def test_the_payload_and_the_wire_keep_every_value() -> None:
    rows = {
        "segments": [{"doc_key": KEY, "content_version": 5, "enc": b"\x00\xff", "chunk": 0}],
        "heads": [{"source_id": DIRECT, "hidden_visible_at": datetime(2026, 1, 2, 3)}],
        "document_mark_events": [{"day": date(2026, 1, 2), "mark_id": DIRECT}],
        "vector_codes": [{"code": [1]}],
    }
    back = cb.rows_of(cb.payload(rows))
    assert back == {k: v for k, v in rows.items() if k != "vector_codes"}
    entry = _forwarded_write()
    [segment] = entry.segments
    assert all(
        getattr(segment, f.name) != f.default
        for f in dataclasses.fields(Segment)
        if f.name != "context"
    )
    assert cb.entry_from_wire(cb.entry_to_wire(entry)) == entry


def test_a_forwarded_segment_and_span_read_past_a_newer_builds_fields() -> None:
    entry = _forwarded_write()
    wire = cb.entry_to_wire(entry)
    sent = wire["d"]["segments"][0]["d"]
    sent["later"] = 1
    sent["spans"][0]["d"]["later"] = 1
    assert cb.entry_from_wire(wire) == entry


def test_a_segment_an_older_build_forwarded_without_keys_reads_as_keyless() -> None:
    """The build before chunk keys sends a segment with no `keys`: the write is taken, its
    chunk holding none, not refused as malformed."""
    entry = _forwarded_write()
    wire = cb.entry_to_wire(entry)
    del wire["d"]["segments"][0]["d"]["keys"]
    [segment] = cb.entry_from_wire(wire).segments
    assert segment == replace(entry.segments[0], keys=())


def test_a_batch_that_did_not_land_is_withdrawn_only_for_versions_with_no_head() -> None:
    new = _head_row(200, "live")
    superseded = _head_row(100, "superseded")
    found = cb.withdrawn([new, superseded], {(KEY, 100): cb.head_version(1, 1)}, 9)
    assert [(h["content_version"], h["state"], h["head_version"]) for h in found] == [
        (200, "withdrawn", 9)
    ]


# Rows of every kind of value a batch log holds, and the payload a build before the current
# encoder wrote for them.
_LOGGED_ROWS: dict[str, list[dict[str, Any]]] = {
    "segments": [{"doc_key": KEY, "content_version": 5, "chunk": 0, "enc": b"\x00\xff"}],
    "heads": [
        {
            "source_id": DIRECT,
            "hidden_visible_at": datetime(2026, 1, 2, 3, 4, 5, 6000),
            "protected_at": None,
            "tags": ["a", "b"],
            "hidden_visible": [],
            "state": cb.Op.WRITE,
            "title": 'caf\u00e9 \U0001f600 "q"',
        }
    ],
    "document_mark_events": [{"day": date(2026, 1, 2), "mark_id": uuid.UUID(int=9)}],
    "item_derivations": [{"counts": {"links": 2, "facets": 0}, "state": "current"}],
    "discussion_turns": [{"low_confidence": [[1, 2, 0.5, -3]], "speaker_keys": []}],
    "metering": [{"value": -1.25, "hour": datetime(2026, 1, 1)}],
    "nested": [{"parts": [{"k": b"x", "u": uuid.UUID(int=1)}, [date(2026, 1, 3)], 7]}],
    "term_df": [{"term": 1, "level": 0, "chunks": 1, "postings": 3, cb.TERM_DF_TOKEN: "t:1"}],
}
_OLD_PAYLOAD = (
    '{"discussion_turns":[{"low_confidence":[[1,2,0.5,-3]],"speaker_keys":[]}],'
    '"document_mark_events":[{"day":{"day":"2026-01-02"},'
    '"mark_id":{"u":"00000000-0000-0000-0000-000000000009"}}],'
    '"heads":[{"hidden_visible":[],"hidden_visible_at":{"t":"2026-01-02T03:04:05.006000"},'
    '"protected_at":null,"source_id":{"u":"00000000-0000-0000-0000-000000000000"},'
    '"state":"write","tags":["a","b"],"title":"caf\\u00e9 \\ud83d\\ude00 \\"q\\""}],'
    '"item_derivations":[{"counts":{"d":{"facets":0,"links":2}},"state":"current"}],'
    '"metering":[{"hour":{"t":"2026-01-01T00:00:00"},"value":-1.25}],'
    '"nested":[{"parts":[{"d":{"k":{"b":"eA=="},'
    '"u":{"u":"00000000-0000-0000-0000-000000000001"}}},[{"day":"2026-01-03"}],7]}],'
    '"segments":[{"chunk":0,"content_version":5,"doc_key":{"b":"N8n997o257yk6FbFu5A7kg=="},'
    '"enc":{"b":"AP8="}}],'
    '"term_df":[{"chunks":1,"dedup_token":"t:1","level":0,"postings":3,"term":1}]}'
)


def test_a_payload_an_older_build_wrote_reads_back_and_is_written_the_same() -> None:
    """Fails when the payload's text changes: a replay reads payloads an older build wrote,
    and a newer build's must read the same. Every kind of value a row holds: bytes, a UUID,
    a time and a day, tagged; a map, a list of tuples, a nested list and dict, a float, a
    null, an enum and text JSON escapes."""
    assert cb.payload(_LOGGED_ROWS) == _OLD_PAYLOAD
    assert cb.rows_of(_OLD_PAYLOAD) == _LOGGED_ROWS
    # A tuple is written as a list, as a row of an Array(Tuple) column holds it.
    turns = {"discussion_turns": [{"low_confidence": [(1, 2, 0.5, -3)], "speaker_keys": ()}]}
    assert cb.payload(turns) == cb.payload({"discussion_turns": _LOGGED_ROWS["discussion_turns"]})


def test_a_payloads_heads_are_read_alone_a_row_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when reading a payload's heads parses a table after them, or a table in one
    call: a take that parsed the whole log of 100 long documents, mostly postings, held the
    loop for half a second. A key named `heads` inside a row is not the table."""
    parsed: list[Any] = []

    class Recording(json.JSONDecoder):
        def raw_decode(self, s: str, idx: int = 0) -> tuple[Any, int]:
            found = super().raw_decode(s, idx)
            parsed.append(found[0])
            return found

    monkeypatch.setattr(cb, "_DECODER", Recording())
    assert cb.heads_of(_OLD_PAYLOAD) == _LOGGED_ROWS["heads"]
    assert not [p for p in parsed if isinstance(p, list)]
    # A table after the heads is never parsed: one cut short reads the same.
    before = cb.payload({t: rows for t, rows in _LOGGED_ROWS.items() if t <= "heads"})
    assert cb.heads_of(before[:-1] + ',"postings":[{"cut') == _LOGGED_ROWS["heads"]
    nested = {"document_parses": [{"counts": {"heads": [1]}}], "segments": [{"chunk": 0}]}
    parsed.clear()
    assert cb.heads_of(cb.payload(nested)) == []
    assert parsed == ["document_parses", {"counts": {"d": {"heads": [1]}}}, "segments"]
    assert cb.heads_of("{}") == []


def _read_in_one_call(text: str) -> dict[str, list[dict[str, Any]]]:
    """A payload's rows read with one `json.loads`, each value converted back."""
    return {
        table: [{k: cb._value(v) for k, v in r.items()} for r in found]
        for table, found in json.loads(text).items()
    }


def test_a_payloads_rows_are_read_a_row_a_call_as_one_parse_reads_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when reading a payload's rows parses a table in one call, or reads other rows
    than one `json.loads` reads: every table a batch logs, sealed and plain values, a
    `term_df` row's token and text JSON escapes."""
    parsed: list[Any] = []

    class Recording(json.JSONDecoder):
        def raw_decode(self, s: str, idx: int = 0) -> tuple[Any, int]:
            found = super().raw_decode(s, idx)
            parsed.append(found[0])
            return found

    at = place("segments", "enc", 7, NS_ID, KEY, 5)
    sealed = cb.seal({"text": "numbers went up"}, DocumentKey(bytes(32)), at)
    row = {"doc_key": KEY, "content_version": 5, "enc": b"\x00\xff", "text_enc": sealed}
    logged = sorted(set(cb.INSERT_ORDER) - cb.NOT_LOGGED)
    # An empty table is left out of the payload.
    rows = {**{t: [row] for t in logged}, **_LOGGED_ROWS, "postings": []}
    text = cb.payload(rows)
    monkeypatch.setattr(cb, "_DECODER", Recording())
    assert cb.rows_of(text) == _read_in_one_call(text) == {t: r for t, r in rows.items() if r}
    assert parsed == [x for t, found in json.loads(text).items() for x in (t, *found)]
    parsed.clear()
    empty = '{"heads":[],"segments":[{"chunk":0}]}'
    assert (
        cb.rows_of(empty) == _read_in_one_call(empty) == {"heads": [], "segments": [{"chunk": 0}]}
    )
    assert parsed == ["heads", "segments", {"chunk": 0}]
    assert cb.rows_of("{}") == {}


def test_chunk_terms_keep_each_chunks_terms_counts_and_length() -> None:
    postings, _ = cp.posting_rows(
        org_id=7,
        ns_id=NS_ID,
        doc_key=KEY,
        content_version=5,
        group_index=0,
        chunks=[cp.Chunk(0, "alpha beta alpha")],
    )
    ident = {"org_id": 7, "ns_id": NS_ID, "doc_key": KEY, "content_version": 5}
    [row] = cb.chunk_terms(ident, postings, (), None)
    assert row["doc_key"] == KEY and row["chunk_length"] == 3 and row["keys"] == []
    counts = dict(zip(row["terms"], row["tfs"], strict=True))
    assert counts == {cp.term_id("alpha") & 0xFFFFFFFF: 2, cp.term_id("beta") & 0xFFFFFFFF: 1}


def test_a_chunks_terms_row_keeps_its_keys_hmacs_and_a_keyed_chunk_with_no_term_its_own() -> None:
    """A chunk's row keeps the keyed HMACs of its keys, so a search by key finds it, and a
    chunk whose words hold no term still takes a row for its keys. Keys and no speaker key
    fail the version."""
    segments = (
        Segment(chunk=0, chunk_count=3, window_start=0, window_end=6, text="alpha ", keys=("a",)),
        Segment(chunk=1, chunk_count=3, window_start=6, window_end=11, text="beta ", keys=()),
        Segment(chunk=2, chunk_count=3, window_start=11, window_end=15, text="x = 1", keys=("b",)),
    )
    postings, _ = cb.postings_and_pairs(
        org_id=7,
        ns_id=NS_ID,
        doc_key=KEY,
        content_version=5,
        group_index=0,
        segments=segments,
        contexts=("", "", ""),
    )
    speaker = SpeakerKey(os.urandom(32))
    ident = {"org_id": 7, "ns_id": NS_ID, "doc_key": KEY, "content_version": 5}
    rows = cb.chunk_terms(ident, postings, segments, speaker)
    [a] = lookup_key_hmacs(speaker, ["a"])
    [b] = lookup_key_hmacs(speaker, ["b"])
    assert [(r["chunk"], r["keys"], len(r["terms"])) for r in rows] == [
        (0, [a], 1),
        (1, [], 1),
        (2, [b], 0),
    ]
    assert rows[2] == {**ident, "chunk": 2, "terms": [], "tfs": [], "chunk_length": 0, "keys": [b]}
    with pytest.raises(ValueError, match="org 7: .* no speaker key"):
        cb.chunk_terms(ident, postings, segments, None)


def test_a_versions_segments_give_its_postings_and_pairs_with_their_passages() -> None:
    """The writer's and the cutover's rows of a version: each chunk's text is its window's,
    and a hidden chunk takes its segment's passage, not the 0 of a mark built without one."""
    segments = [
        Segment(chunk=0, chunk_count=2, window_start=0, window_end=11, text="alpha beta "),
        Segment(
            chunk=1,
            chunk_count=2,
            window_start=11,
            window_end=22,
            text="gamma delta",
            hidden=1,
            hidden_reason="screen",
            hidden_passage=77,
        ),
    ]
    postings, pairs = cb.postings_and_pairs(
        org_id=1,
        ns_id=2,
        doc_key=KEY,
        content_version=3,
        group_index=4,
        segments=segments,
        contexts=["ctx", ""],
    )
    assert {(p.term, p.chunk, p.group_index, p.hidden, p.hidden_passage) for p in pairs} == {
        (cp.term_id("ctx alpha"), 0, 4, 0, 0),
        (cp.term_id("alpha beta"), 0, 4, 0, 0),
        (cp.term_id("gamma delta"), 1, 4, 1, 77),
    }
    # Both are the rows of the same chunks, with the segments' passages.
    chunks = [
        cp.Chunk(0, "alpha beta ", "ctx"),
        cp.Chunk(1, "gamma delta", mark=ChunkMark("screen", hidden=1)),
    ]
    alone, paired = cp.posting_rows(
        org_id=1, ns_id=2, doc_key=KEY, content_version=3, group_index=4, chunks=chunks
    )
    assert postings == [p._replace(hidden_passage=77 if p.chunk else 0) for p in alone]
    assert pairs == [p._replace(hidden_passage=77 if p.chunk else 0) for p in paired]


# -- the batch, on fakes ---------------------------------------------------------------------


class _Fakes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.heads: list[StoredHead] = []
        self.holds: list[dict[str, Any]] = []
        self.renewed: bool = True
        self.key = SourceKey(os.urandom(32))
        self.speaker = SpeakerKey(os.urandom(32))
        # The newest head version of each (doc_key, content_version) the shard holds.
        self.held: dict[tuple[bytes, int], int] = {}
        # The directory rows this process caches.
        self.cached: dict[str, Directory] = {}
        # The table whose insert fails, once.
        self.fail: str | None = None
        self.newest: batch_logs.Log | None = None
        # The shard's groups, its stored vectors and its centres' generations and rows.
        self.groups: dict[bytes, Group] = {GROUP.id: GROUP}
        self.stored: list[vector_lists.ChunkVector] = []
        self.generations: list[vector_lists.Generation] = []
        self.centres: dict[tuple[str, int], vector_lists.Centres] = {}
        # The training checks a batch started, by the trainer's bucket.
        self.trainings: list[Any] = []
        # Each table's last insert's deduplication token.
        self.tokens: dict[str, str] = {}
        # The document keys legal holds keep in `held_keys` rows, by (doc_key, version).
        self.doc_held: dict[tuple[bytes, int], DocumentKey] = {}
        # The source shards of the namespace's flipped move whose copy is not dropped yet.
        self.draining: list[ShardRange] = []


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Fakes]:
    f = _Fakes()

    async def shard(_b: Any) -> Any:
        return "shard"

    async def heads_of(_c: Any, _o: int, _n: int, keys: Any) -> list[StoredHead]:
        f.calls.append(("heads_of", sorted(keys)))
        return [h for h in f.heads if h.doc_key in set(keys)]

    async def batch_keys(
        _conn: Any, _org: str, addresses: Any, refs: Any, _ns: str, *, speaker: bool = False
    ) -> Any:
        f.calls.append(("keys", None))
        sealing = {a: (1, f.key) for a in addresses}
        read = {r: f.key for r in refs}
        found = f.speaker if speaker else None
        return source_keys.BatchKeys(sealing, read, list(f.holds), speaker=found)

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[None]:
        yield None

    async def stored_indexes(*_a: Any) -> dict[bytes, int]:
        return {}

    async def largest_index(*_a: Any) -> None:
        return None

    async def stored_groups(_c: Any, _o: int, _n: int, ids: Any) -> dict[bytes, Group]:
        f.calls.append(("stored_groups", sorted(ids)))
        return {g: f.groups[g] for g in ids if g in f.groups}

    async def vectors_of(_c: Any, _o: int, _n: int, versions: Any, models: Any) -> list[Any]:
        f.calls.append(("vectors_of", sorted(versions)))
        return [
            s
            for s in f.stored
            if (s.doc_key, s.content_version) in set(versions) and s.model in models
        ]

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        f.calls.append(("generations", None))
        return list(f.generations)

    async def centres(_c: Any, _o: int, _n: int, model: str, generation: int) -> Any:
        f.calls.append(("centres", (model, generation)))
        return f.centres[(model, generation)]

    async def write_log(_c: Any, log: batch_logs.Log) -> None:
        ch._check_attempt()  # as the client runs it before each attempt
        f.calls.append(("log", log))

    async def insert(_c: Any, table: str, rows: Any, token: str = "") -> None:
        assert rmt_carry.sent_under_lease()
        if not rows:
            return  # as shard_writes.insert: no rows, no statement
        if f.fail == table:
            f.fail = None
            raise RuntimeError(f"{table} insert failed")
        f.calls.append((table, list(rows)))
        f.tokens[table] = token

    async def renew(lease: leases.RowLease) -> bool:
        f.calls.append(("recheck", lease.name))
        lease.lost = not f.renewed
        return f.renewed

    async def mark(*_a: Any, **_k: Any) -> None:
        f.calls.append(("pass_marks", None))

    async def versions_held(_c: Any, _o: int, _n: int, versions: Any) -> dict[Any, int]:
        f.calls.append(("versions_held", sorted(versions)))
        return {v: at for v, at in f.held.items() if v in set(versions)}

    async def reuse(_c: Any, _o: int, _n: int, _k: bytes, model: str, **kw: Any) -> list[Any]:
        f.calls.append(("reuse", model))
        return [None] * len(kw["chunks"])

    async def resolve(_org: str, _names: Any) -> Resolution:
        return Resolution(dict(f.cached))

    async def newest_below(_c: Any, _o: int, _n: int, _b: int, below: int) -> Any:
        f.calls.append(("newest_below", below))
        return f.newest

    async def held_document_keys(_e: Any, c: Any, versions: Any) -> dict[Any, DocumentKey]:
        f.calls.append(("held_keys", (c, set(versions))))
        return {v: f.doc_held[v] for v in versions if v in f.doc_held}

    async def training_check(trainer: Any) -> None:
        f.trainings.append(trainer)

    async def draining(_org: str, _ns: str, _ns_id: int) -> list[ShardRange]:
        return list(f.draining)

    monkeypatch.setattr(cw, "_shard", shard)
    monkeypatch.setattr(cw.content_moves, "draining", draining)
    monkeypatch.setattr(shard_writes, "heads_of", heads_of)
    monkeypatch.setattr(source_keys, "batch_keys", batch_keys)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(cw.group_store, "stored_indexes", stored_indexes)
    monkeypatch.setattr(cw.group_store, "largest_index", largest_index)
    monkeypatch.setattr(cw.group_store, "stored_groups", stored_groups)
    monkeypatch.setattr(code_store, "vectors_of", vectors_of)
    monkeypatch.setattr(code_store, "generations", generations)
    monkeypatch.setattr(code_store, "centres", centres)
    monkeypatch.setattr(batch_logs, "write", write_log)
    monkeypatch.setattr(batch_logs, "newest_below", newest_below)
    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(shard_writes, "versions_held", versions_held)
    monkeypatch.setattr(shard_holds, "held_document_keys", held_document_keys)
    monkeypatch.setattr(leases, "renew_writer_row", renew)
    monkeypatch.setattr(cw, "mark_recount", mark)
    monkeypatch.setattr(cw.content_vectors, "reuse", reuse)
    monkeypatch.setattr(content_directory, "resolve", resolve)
    monkeypatch.setattr(ch, "get_client", lambda: "cell")
    monkeypatch.setattr(cw.vector_training, "run", training_check)
    # The org's usage as this process read it, at its bucket's start: none.
    content_quotas._orgs.clear()
    content_quotas.seed("acme", cm.Usage())
    yield f
    content_quotas._orgs.clear()
    org_quota.reset()


def _bucket(entry: Directory = DIRECTORY, bucket: int = 0) -> cw.Bucket:
    lease = leases.RowLease(cw.lease_name(7, NS_ID, bucket), ttl_s=30)
    lease.renewal_landed(time.monotonic())
    b = cw.Bucket(entry, bucket, lease, started=True, epoch=2)
    cw._writers.buckets[b.key] = b
    return b


_RECORDS = frozenset({*cb.INSERT_ORDER, "log", "pass_marks", "writer_epochs"})


def _inserted(f: _Fakes) -> dict[str, Any]:
    return {n: v for n, v in f.calls if n in cb.INSERT_ORDER}


def _tables(f: _Fakes) -> list[str]:
    return [name for name, _ in f.calls if name in _RECORDS]


def _metered(f: _Fakes) -> dict[str, int]:
    """The batch's `metering` rows, by measure."""
    return {r["metric"]: r["value"] for n, v in f.calls if n == "metering" for r in v}


def _logs(f: _Fakes) -> list[batch_logs.Log]:
    return [v for n, v in f.calls if n == "log"]


async def test_a_batch_logs_first_inserts_before_its_heads_and_its_sync_entries_last(
    fakes: _Fakes,
) -> None:
    b = _bucket()
    entry = _write(
        rows={"held_keys": ({"hold_no": 1, "wrapped_key": "k"},)}, sync=({"entry": "e"},)
    )
    assert await cw.run(b, [entry]) == [None]
    order = _tables(fakes)
    assert order[0] == "log"
    heads = order.index("heads")
    before = set(order[1:heads])
    assert {"segments", "postings", "pair_postings", "chunk_terms", "term_df"} <= before
    assert "held_keys" in before
    assert {"access_groups", "embed_queue"} <= before and before <= set(cb.BEFORE_HEADS)
    assert order[heads + 1 :] == ["sync_entries"]
    names = [n for n, _ in fakes.calls]
    assert names.index("recheck") > names.index("heads")
    # The batch's rows name no `ins_time` but its queue rows, which hold one time the writer
    # read, in their key, so a retry or a replay inserts the same rows; its heads carry its
    # head version.
    inserted = [(n, v) for n, v in fakes.calls if n in cb.INSERT_ORDER]
    assert all("ins_time" not in r for n, found in inserted if n != "embed_queue" for r in found)
    queued = [r for n, found in inserted if n == "embed_queue" for r in found]
    assert queued and len({r["ins_time"] for r in queued}) == 1
    rows = dict(inserted)
    [head] = rows["heads"]
    assert head["head_version"] == cb.head_version(2, 1) and head["state"] == "live"
    assert rows["held_keys"][0]["content_version"] == head["content_version"]
    [log] = _logs(fakes)
    assert log.kind == "batch" and log.head_version == head["head_version"]
    assert b.prev_landed and b.batch == 1 and b.unclosed is None


async def test_the_batch_log_carries_every_row_but_codes_and_each_term_df_rows_token(
    fakes: _Fakes,
) -> None:
    b = _bucket()
    assert await cw.run(b, [_write()]) == [None]
    [log] = _logs(fakes)
    logged = cb.rows_of(log.payload)
    inserted = _inserted(fakes)
    for table in ("segments", "postings", "pair_postings", "chunk_terms", "embed_queue", "heads"):
        assert len(logged[table]) == len(inserted[table]), table
    tokens = {r.pop(cb.TERM_DF_TOKEN) for r in logged["term_df"]}
    [token] = tokens
    assert token.startswith(f"term_df:7:{NS_ID}:{KEY.hex()}:")
    assert logged["term_df"] == inserted["term_df"]


def _mixed_writes() -> list[Entry]:
    """A write of each kind the byte-for-byte check covers: labelled; with hidden text, a
    context and sealed metadata; with an upload's original and per-document rows, sealed,
    dated and mapped; and of empty text."""
    span = HiddenSpan(
        passage_sha256="a" * 64, reason="markup_comment", place="body", start=17, end=31
    )
    hidden = (
        Segment(chunk=0, chunk_count=2, window_start=0, window_end=17, text="alpha beta gamma "),
        Segment(
            chunk=1,
            chunk_count=2,
            window_start=17,
            window_end=39,
            text="<!-- delta --> epsilon",
            path=("Plan",),
            hidden=1,
            hidden_reason="markup_comment",
            hidden_passage=7,
            spans=(span,),
        ),
    )
    at = datetime(2026, 1, 2, 3)
    carried = {
        "document_blobs": (
            {"sha256": "b" * 64, "hold_no": 0, "part": 0, "data": b"%PDF\x00\xff", "size": 6},
        ),
        "document_parses": ({"sections_enc": '[{"path": ["Intro"]}]', "parser": "md"},),
        "document_mark_events": (
            {"repo_id": "r", "day": date(2026, 1, 2), "mark_id": uuid.UUID(int=9), "at": at},
        ),
        "item_derivations": ({"state": "current", "counts": {"links": 2}, "actor": "a"},),
    }
    empty = (Segment(chunk=0, chunk_count=1, window_start=0, window_end=0, text=""),)
    return [
        _write("doc://a", head={"label_set_id": 3, "title": "t", "tags": ["a"]}),
        replace(_write("doc://b", sealed={"title": "s"}), segments=hidden, contexts=("c", "")),
        _write("doc://c", rows=carried),
        replace(_write("doc://d"), segments=empty),
    ]


class _Noon(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return datetime(2026, 1, 1, 12, tzinfo=tz)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _canonical(rows: object) -> str:
    """`rows` as JSON with sorted keys, a value JSON does not hold as its repr: a text no
    reorder of a row's keys changes, as no stored byte depends on that order."""
    return json.dumps(rows, sort_keys=True, default=repr)


async def test_a_batchs_rows_sealed_values_and_log_stay_byte_for_byte(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows a batch inserts, the values it seals or its log's payload change
    by a byte, with the clock and the random draws held: a retry resends a logged batch's
    bytes, and a replay of a log an older build wrote inserts what it holds. The digests are
    of the payload text and of each insert's rows a build that ran the batch on the event
    loop wrote, so a failure names the inserts that changed."""
    monkeypatch.setattr(os, "urandom", lambda n: b"\x07" * n)
    monkeypatch.setattr(cb.time, "time_ns", lambda: 1_767_225_600_000_000_000)
    monkeypatch.setattr(cw, "datetime", _Noon)
    monkeypatch.setattr(cw.content_metering, "this_hour", lambda: datetime(2026, 1, 1))
    fakes.key = SourceKey(bytes(32))
    assert await cw.run(_bucket(), _mixed_writes()) == [None] * 4
    [log] = _logs(fakes)
    inserted = [(name, rows) for name, rows in fakes.calls if name in cb.INSERT_ORDER]
    assert _digest(log.payload) == "c1c1a92ba359c56e"
    assert [(name, _digest(_canonical(rows))) for name, rows in inserted] == [
        ("segments", "8455f39369e0b549"),
        ("chunk_terms", "88d07ae96a7d0856"),
        ("postings", "f045e78499bff268"),
        ("pair_postings", "0faa95c414d41843"),
        ("document_parses", "c29b36345e9a0e2a"),
        ("document_mark_events", "71ba1aa71c0d6eef"),
        ("item_derivations", "5aa939ff010d7d52"),
        ("embed_queue", "f57351312b533653"),
        ("access_groups", "75e63195375ffb13"),
        ("access_principal_groups", "4adb258418e74860"),
        ("document_blobs", "757ca0413864bc0f"),
        ("metering", "8c415d379bce1ba3"),
        ("term_df", "80367462f7a5d19b"),
        ("term_df", "76cab11b893b6bbd"),
        ("term_df", "1b180d4a0a61b7c5"),
        ("heads", "30b5908bff2c8fa1"),
    ]


_PHRASE = "quarterly numbers went up across every region again".split()


@functools.cache
def _long_document() -> tuple[Segment, ...]:
    """A document of about 2,800 tokens of four characters, in windows of about 265 tokens
    as the chunker cuts them, of a few distinct words, so the rows of 800 of them fit a
    test."""
    text = " ".join(itertools.islice(itertools.cycle(_PHRASE), 2_800))[: 2_800 * 4]
    starts = range(0, len(text), 1_060)
    return tuple(
        Segment(
            chunk=i,
            chunk_count=len(starts),
            window_start=a,
            window_end=min(a + 1_060, len(text)),
            text=text[a : a + 1_060],
        )
        for i, a in enumerate(starts)
    )


def _threads_of(monkeypatch: pytest.MonkeyPatch, *steps: tuple[Any, str]) -> dict[str, set[str]]:
    """The names of the threads each of `steps`, a module and a function of it, runs on."""
    ran: dict[str, set[str]] = {name: set() for _, name in steps}

    def recording(name: str, step: Callable[..., Any]) -> Callable[..., Any]:
        def recorded(*args: Any, **kwargs: Any) -> Any:
            ran[name].add(threading.current_thread().name)
            return step(*args, **kwargs)

        return recorded

    for module, name in steps:
        monkeypatch.setattr(module, name, recording(name, getattr(module, name)))
    return ran


async def test_each_cpu_step_of_a_batch_runs_on_the_build_thread(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a step of a batch's build runs on the event loop: a write's sealed
    segments, index, carried rows and sealed head, a carry's rows, a restore's index, the
    log's payload and the grouping of the inserts. A step of a hundred long documents held
    the loop for up to a second."""
    ran = _threads_of(
        monkeypatch,
        (cw.segments, "seal"),
        (cw, "_index"),
        (cw, "_carry"),
        (cw, "_sealed_head"),
        (cb, "payload"),
        (cw, "_before_heads"),
    )
    fakes.heads = [
        _head(100, cb.head_version(1, 1), "deleted"),
        _head(100, cb.head_version(1, 1), uri="doc://c"),
    ]
    restore = Entry(
        URI,
        Op.RESTORE,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
    )
    kept = {"hold_no": 1, "wrapped_key": b"k", "doc_key": b"x" * 16, "content_version": 1}
    carry = Entry("doc://c", Op.CARRY, content_version=100, rows={"held_keys": (kept,)})
    assert await cw.run(_bucket(), [_write("doc://w"), carry, restore]) == [None] * 3
    assert ran == dict.fromkeys(ran, {"loom-content-build_0"})


async def test_a_take_reads_the_heads_of_the_batch_it_closes_on_the_build_thread(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a take reads the heads of the batch a previous holder left open on the
    event loop: the tables before them are parsed there too (`cb.heads_of`)."""
    ran = _threads_of(monkeypatch, (cb, "heads_of"))
    _epochs(monkeypatch, own=4, top=4)
    at = cb.head_version(3, 7)
    payload = cb.payload({"heads": [{**_head_row(200, "live"), "head_version": at}]})
    fakes.newest = batch_logs.Log(
        7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC)
    )
    fakes.held = {(KEY, 200): at}
    await cw._open_epoch(_bucket(), "shard")  # type: ignore[arg-type]
    assert ran == {"heads_of": {"loom-content-build_0"}}


async def test_eight_batches_of_long_documents_leave_the_loop_free_while_they_build(
    fakes: _Fakes,
) -> None:
    """The loop stays free while 8 batches of 100 documents of about 2,800 tokens build: a
    timer task on it is never late by 100 ms. Built on the loop, they held it for seconds,
    and every request, lease renewal and worker of the process waited, a Postgres statement
    past its client timeout among them. A smoke test with fake stores: each step's thread is
    pinned by `test_each_cpu_step_of_a_batch_runs_on_the_build_thread`, and the bound with a
    real ClickHouse and driver is a measurement."""
    segments = _long_document()
    many = Directory(
        **{**DIRECTORY.__dict__, "shards": (ShardRange(0, 7, 1),), "writer_buckets": 8}
    )
    batches = [
        (
            _bucket(many, n),
            [
                replace(_write(f"doc://{n}/{i}"), segments=segments, contexts=("",) * len(segments))
                for i in range(100)
            ],
        )
        for n in range(8)
    ]
    late: list[float] = []
    building = True

    async def timer() -> None:
        while building:
            at = time.perf_counter()
            await asyncio.sleep(0.01)
            late.append(time.perf_counter() - at - 0.01)

    # As a server's startup does (`boot.freeze_startup_heap`; tests/conftest.py unfreezes):
    # a full collection then walks what was made since, not the heap of every module this
    # test process loaded, whose walk alone can hold the loop past the bound.
    gc.collect()
    gc.freeze()
    ticking = asyncio.create_task(timer())
    try:
        results = await asyncio.gather(*(cw.run(b, entries) for b, entries in batches))
    finally:
        building = False
        await ticking
    assert results == [[None] * 100] * 8
    assert len(_logs(fakes)) == 8
    assert max(late) < 0.1, f"the loop waited {max(late):.3f} s"


async def test_a_writes_pairs_sit_beside_its_postings_and_count_in_no_term_statistic(
    fakes: _Fakes,
) -> None:
    """A write inserts its version's pairs with its postings, under the same keys and group
    index, and builds its `chunk_terms` rows and `term_df` deltas from its words alone."""
    assert await cw.run(_bucket(), [_write()]) == [None]
    inserted = _inserted(fakes)
    words = [cp.Posting(**r) for r in inserted["postings"]]
    pairs = [cp.Posting(**r) for r in inserted["pair_postings"]]
    # "up" is no term: "quarterly numbers went up" pairs its first three words.
    assert sorted(p.term for p in pairs) == sorted(
        cp.term_id(t) for t in ("quarterly numbers", "numbers went")
    )
    ids = {(p.org_id, p.ns_id, p.doc_key8, p.content_version, p.group_index) for p in words}
    assert {(p.org_id, p.ns_id, p.doc_key8, p.content_version, p.group_index) for p in pairs} == ids
    [version] = {p.content_version for p in words}
    ident = {"org_id": 7, "ns_id": NS_ID, "doc_key": KEY, "content_version": version}
    assert inserted["chunk_terms"] == cb.chunk_terms(ident, words, (), None)
    counts = cp.term_counts(words, chunk_sign=1, posting_sign=1)
    assert inserted["term_df"] == [c._asdict() for c in counts]


async def test_a_writes_keyed_chunks_keep_their_keys_hmacs_and_a_restore_indexes_them_again(
    fakes: _Fakes,
) -> None:
    """A write whose chunks hold keys reads the org's speaker key in its key statement and
    keeps each key's HMAC under a subkey of it on its chunk's `chunk_terms` row, never the
    key. A restore indexes the keys of the segments it carries again, and the batch log
    carries the rows as inserted."""
    keyed = replace(_segment(), keys=("sql:orders", "sql:items"))
    b = _bucket()
    assert await cw.run(b, [replace(_write(), segments=(keyed,))]) == [None]
    [row] = _inserted(fakes)["chunk_terms"]
    assert row["keys"] == lookup_key_hmacs(fakes.speaker, ["sql:orders", "sql:items"])
    assert not {"sql:orders", "sql:items"} & set(row["keys"])
    [log] = _logs(fakes)
    assert cb.rows_of(log.payload)["chunk_terms"] == [row]

    fakes.calls.clear()
    fakes.speaker = SpeakerKey(os.urandom(32))
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    restore = Entry(
        URI,
        Op.RESTORE,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        segments=(keyed,),
        contexts=("",),
        group=GROUP,
    )
    assert await cw.run(b, [restore]) == [None]
    [row] = _inserted(fakes)["chunk_terms"]
    assert row["content_version"] == 100
    assert row["keys"] == lookup_key_hmacs(fakes.speaker, ["sql:orders", "sql:items"])


async def test_a_batch_with_no_keyed_chunk_reads_no_speaker_key(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[bool] = []
    read_keys = source_keys.batch_keys

    async def recorded(*a: Any, speaker: bool = False) -> Any:
        asked.append(speaker)
        return await read_keys(*a, speaker=speaker)

    monkeypatch.setattr(source_keys, "batch_keys", recorded)
    assert await cw.run(_bucket(), [_write()]) == [None]
    keyed = replace(_segment(), keys=("sql:orders",))
    assert await cw.run(_bucket(), [replace(_write(), segments=(keyed,))]) == [None]
    assert asked == [False, True]
    [_, row] = [r for n, rows in fakes.calls if n == "chunk_terms" for r in rows]
    assert row["keys"] == lookup_key_hmacs(fakes.speaker, ["sql:orders"])


async def test_a_metadata_change_writes_one_head_and_no_segment_vector_or_posting(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket()
    change = Entry(
        URI,
        Op.METADATA,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        head={"hidden_visible": [7], "hidden_visible_by": "p", "title": "new"},
    )
    assert await cw.run(b, [change]) == [None]
    assert _tables(fakes) == ["log", "heads"]
    [head] = _inserted(fakes)["heads"]
    assert head["content_version"] == 100 and head["hidden_visible"] == [7]
    assert head["state"] == "live" and head["head_version"] == cb.head_version(2, 1)


async def test_a_carry_writes_its_rows_for_its_version_and_logs_them_with_no_head(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    kept = {"hold_no": 1, "wrapped_key": b"k", "doc_key": b"x" * 16, "content_version": 1}
    carry = Entry(URI, Op.CARRY, content_version=100, rows={"held_keys": (kept,)})
    absent = Entry("doc://b", Op.CARRY, content_version=5, rows={"held_keys": (kept,)})
    assert await cw.run(_bucket(), [carry, absent]) == [None, Refusal.ABSENT]
    assert _tables(fakes) == ["log", "held_keys"]
    [row] = _inserted(fakes)["held_keys"]
    # The writer fills in its namespace and the version the carry names.
    assert (row["org_id"], row["ns_id"], row["namespace"]) == (7, NS_ID, "team")
    assert (row["doc_key"], row["content_version"], row["hold_no"]) == (KEY, 100, 1)
    [log] = _logs(fakes)
    assert (log.kind, log.head_version) == ("batch", cb.head_version(2, 1))
    assert cb.rows_of(log.payload) == {"held_keys": [row]}


async def test_a_carry_seals_each_sealed_column_under_its_versions_key_at_its_row(
    fakes: _Fakes,
) -> None:
    """A per-document row's sealed columns, held plain by the entry, are sealed under the
    stored version's document key at a place that names the row's key, so a value opens in
    no other row; its plain columns stay as they are."""
    wrap_key, _ = subkeys(fakes.key)
    document = DocumentKey(os.urandom(32))
    fakes.heads = [_head(100, cb.head_version(1, 1), wrapped_key=wrap(wrap_key, document))]
    parse = {"sections_enc": '[{"path": ["Intro"]}]', "parser": "markdown", "version": 3}
    mark = {"cause": "code", "mark_id": uuid.UUID(int=9), "parts_enc": ["a"], "version": 3}
    carry = Entry(
        URI,
        Op.CARRY,
        content_version=100,
        rows={"document_parses": (parse,), "document_marks": (mark,)},
    )
    assert await cw.run(_bucket(), [carry]) == [None]
    inserted = _inserted(fakes)
    [stored] = inserted["document_parses"]
    assert stored["parser"] == "markdown" and stored["sections_enc"] != parse["sections_enc"]
    at = place("document_parses", "sections_enc", 7, NS_ID, KEY, 100)
    assert unseal(stored["sections_enc"], document, at) == parse["sections_enc"]
    [marked] = inserted["document_marks"]
    at = place("document_marks", "parts_enc", 7, NS_ID, KEY, 100, "code", str(uuid.UUID(int=9)))
    assert unseal(marked["parts_enc"], document, at) == ["a"]
    with pytest.raises(SealBroken):
        unseal(
            marked["parts_enc"], document, place("document_marks", "parts_enc", 7, NS_ID, KEY, 100)
        )
    # The batch log carries the rows as sealed, which a replay inserts as they are.
    [log] = _logs(fakes)
    assert cb.rows_of(log.payload)["document_parses"] == [stored]


async def test_a_write_seals_its_carried_rows_under_its_new_versions_key(fakes: _Fakes) -> None:
    turn = {"revision": 1, "topic_enc": "standup", "kind": "transcript", "version": 1}
    assert await cw.run(_bucket(), [_write(rows={"discussion_turns": (turn,)})]) == [None]
    inserted = _inserted(fakes)
    [head] = inserted["heads"]
    [stored] = inserted["discussion_turns"]
    wrap_key, _ = subkeys(fakes.key)
    document = unwrap(wrap_key, head["wrapped_key"])
    version = head["content_version"]
    assert (stored["doc_key"], stored["content_version"]) == (KEY, version)
    at = place("discussion_turns", "topic_enc", 7, NS_ID, KEY, version, 1)
    assert unseal(stored["topic_enc"], document, at) == "standup"


async def test_a_carry_of_per_document_rows_whose_key_is_gone_is_refused_as_erased(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-document rows belong to their version's text, sealed columns or not: with its
    key gone they go nowhere, while a legal hold's rows still go onto the version."""
    fakes.heads = [_head(100, cb.head_version(1, 1), wrapped_key=b"w")]

    async def keys_without_reads(
        _c: Any, _org: str, addresses: Any, refs: Any, _ns: str, **_: Any
    ) -> Any:
        return source_keys.BatchKeys({a: (1, fakes.key) for a in addresses}, {}, [])

    monkeypatch.setattr(source_keys, "batch_keys", keys_without_reads)
    sealed = Entry(
        URI, Op.CARRY, content_version=100, rows={"document_parses": ({"sections_enc": "s"},)}
    )
    plain = Entry(URI, Op.CARRY, content_version=100, rows={"datasets": ({"dataset_id": "d"},)})
    wait = Entry(URI, Op.CARRY, content_version=100, rows={"hold_waits": ({"hold": 1},)})
    assert await cw.run(_bucket(), [sealed, plain, wait]) == [Refusal.ERASED, Refusal.ERASED, None]
    inserted = _inserted(fakes)
    assert "document_parses" not in inserted and "datasets" not in inserted
    assert [r["hold"] for r in inserted["hold_waits"]] == [1]


@pytest.mark.parametrize(
    ("state", "refusal"),
    [
        ("erased", Refusal.ERASED),
        (cb.WITHDRAWN, Refusal.ABSENT),
        (cb.TAKEN_BACK, Refusal.ABSENT),
        ("deleted", None),
        ("superseded", None),
    ],
)
def test_per_document_rows_go_onto_no_ended_version_that_no_head_row_of_theirs_masks(
    state: str, refusal: Refusal | None
) -> None:
    """A carry writes no head row, so the masking pass never stages its rows: per-document
    rows go onto no erased, withdrawn or taken-back version. A deleted version keeps them
    for a restore and a superseded one for history reads; a hold's rows go onto any."""
    heads = [_head(100, cb.head_version(1, 1)), _head(100, cb.head_version(1, 2), state)]
    links = Entry(URI, Op.CARRY, content_version=100, rows={"document_links": ({"kind": "k"},)})
    kept = Entry(URI, Op.CARRY, content_version=100, rows={"held_keys": ({"hold_no": 1},)})
    assert cb.check([links, kept], heads) == [refusal, None]


async def test_a_turns_sync_entries_alone_land_in_a_batch_with_no_head(fakes: _Fakes) -> None:
    turn = ({"source_id": DIRECT, "entry": "e", "member": "m"},)
    alone = Entry("sync:s", Op.SYNC, sync=turn)
    assert cb.check([alone], []) == [None]
    assert cb.held(alone, [], None) is None
    assert await cw.run(_bucket(), [alone]) == [None]
    inserted = _inserted(fakes)
    assert "heads" not in inserted
    [row] = inserted["sync_entries"]
    assert (row["entry"], row["namespace"]) == ("e", "team")
    assert cb.entry_from_wire(cb.entry_to_wire(alone)) == alone
    with pytest.raises(ValueError, match="a sync entry carries"):
        Entry("sync:s", Op.SYNC)
    with pytest.raises(ValueError, match="a sync entry carries"):
        Entry("sync:s", Op.SYNC, sync=turn, content_version=5)


async def test_an_operation_writes_a_batch_in_an_epoch_it_opens_under_its_own_lease(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operation that holds every writer lease, a namespace erasure under a hold, writes
    its rows as a batch of an epoch above the namespace's, opened as a take opens one, so
    the next holder's take closes it and a restore replays it. Its bucket is not this
    process's writer, and starts no training."""
    _epochs(monkeypatch, own=0, top=4)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    lease = leases.RowLease(cw.lease_name(7, NS_ID, 0), ttl_s=30)
    lease.renewal_landed(time.monotonic())
    carry = Entry(URI, Op.CARRY, content_version=100, rows={"held_keys": ({"hold_no": 1},)})
    absent = Entry("doc://b", Op.CARRY, content_version=5, rows={"held_keys": ({"hold_no": 1},)})
    assert await cw.write_as_operation(DIRECTORY, [lease], [absent, carry]) == [
        Refusal.ABSENT,
        None,
    ]
    assert _tables(fakes) == ["writer_epochs", "log", "held_keys"]
    [log] = _logs(fakes)
    assert (log.kind, log.head_version) == ("batch", cb.head_version(5, 1))
    assert ("recheck", lease.name) in fakes.calls
    assert cw._writers.buckets == {} and fakes.trainings == []
    # A lease gone stale by the batch writes no log and no row.
    fakes.calls.clear()
    _stale(lease)
    with pytest.raises(cw.WriterStarting):
        await cw.write_as_operation(DIRECTORY, [lease], [carry])
    assert "log" not in _tables(fakes) and "held_keys" not in _tables(fakes)


async def test_a_sealed_change_whose_key_is_gone_is_refused_alone(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "doc://b"
    fakes.heads = [
        _head(100, cb.head_version(1, 1), wrapped_key=b"w"),
        _head(50, cb.head_version(1, 1), uri=other),
    ]
    b = _bucket()

    async def keys_without_reads(
        _c: Any, _org: str, addresses: Any, refs: Any, _ns: str, **_: Any
    ) -> Any:
        return source_keys.BatchKeys({a: (1, fakes.key) for a in addresses}, {}, [])

    monkeypatch.setattr(source_keys, "batch_keys", keys_without_reads)
    sealed = Entry(
        URI,
        Op.METADATA,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        sealed={"description": "d"},
    )
    plain = Entry(other, Op.METADATA, over=Read(50, cb.head_version(1, 1)), content_version=50)
    assert await cw.run(b, [sealed, plain]) == [Refusal.ERASED, None]
    [head] = _inserted(fakes)["heads"]
    assert head["source_uri"] == other
    # The shard was asked for a hold's key of the sealed version only.
    assert [a for n, a in fakes.calls if n == "held_keys"] == [("shard", {(KEY, 100)})]


async def test_a_sealed_change_opens_a_version_a_document_hold_keeps_once_its_key_is_gone(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sealed metadata change of a version whose source key is gone, but which a
    document hold keeps in a `held_keys` row, seals again under the kept document key."""
    document = DocumentKey(os.urandom(32))
    fakes.heads = [_head(100, cb.head_version(1, 1), wrapped_key=b"w")]
    fakes.doc_held = {(KEY, 100): document}

    async def keys_without_reads(
        _c: Any, _org: str, addresses: Any, refs: Any, _ns: str, **_: Any
    ) -> Any:
        return source_keys.BatchKeys({a: (1, fakes.key) for a in addresses}, {}, [])

    monkeypatch.setattr(source_keys, "batch_keys", keys_without_reads)
    read = Read(100, cb.head_version(1, 1))
    sealed = Entry(URI, Op.METADATA, over=read, content_version=100, sealed={"description": "d"})
    assert await cw.run(_bucket(), [sealed]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert head["content_version"] == 100 and head["state"] == "live"
    at = place("heads", "enc", 7, NS_ID, KEY, 100)
    assert unseal(head["enc"], document, at) == {"description": "d"}


async def test_a_version_whose_key_was_read_asks_the_shard_for_no_held_key(
    fakes: _Fakes,
) -> None:
    wrap_key, _ = subkeys(fakes.key)
    wrapped = wrap(wrap_key, DocumentKey(os.urandom(32)))
    fakes.heads = [_head(100, cb.head_version(1, 1), wrapped_key=wrapped)]
    read = Read(100, cb.head_version(1, 1))
    sealed = Entry(URI, Op.METADATA, over=read, content_version=100, sealed={"description": "d"})
    assert await cw.run(_bucket(), [sealed]) == [None]
    assert [n for n, _ in fakes.calls if n == "held_keys"] == []


async def test_an_erased_head_keeps_its_evidence_and_no_key_group_or_person(
    fakes: _Fakes,
) -> None:
    named = {
        "wrapped_key": b"w",
        "title": "t",
        "tags": ["source:crm"],
        "user_id": "ann",
        "session_id": "s1",
        "actor": "user:ann",
        "published_by": "ann",
        "hidden_visible": [3],
    }
    fakes.heads = [_head(100, cb.head_version(1, 1), revision=4, **named)]
    b = _bucket()
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    assert await cw.run(b, [erase]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert {c: head[c] for c in cb.ERASED_COLUMNS} == dict(cb.ERASED_COLUMNS)
    assert head["access_group"] == GROUP_ZERO and head["state"] == "erased"
    kept = (head["doc_key"], head["content_version"], head["revision"], head["content_sha256"])
    assert kept == (KEY, 100, 4, "h1") and head["source_uri"] == URI
    # The live version ended: its terms are counted again.
    assert "pass_marks" in _tables(fakes)


async def test_a_scrub_writes_the_person_columns_it_names_and_keeps_the_rest(
    fakes: _Fakes,
) -> None:
    old = _head(90, cb.head_version(1, 1), "superseded", protected_by="ann", title="old")
    live = _head(100, cb.head_version(1, 2), published_by="Ann", user_id="bob", title="t")
    fakes.heads = [old, live]
    b = _bucket()
    scrubs = [
        Entry(URI, Op.SCRUB, content_version=v, head={c: ERASED}, erasure=True)
        for v, c in ((100, "published_by"), (90, "protected_by"))
    ]
    assert await cw.run(b, scrubs) == [None, None]
    heads = {h["content_version"]: h for h in _inserted(fakes)["heads"]}
    assert (heads[100]["state"], heads[100]["published_by"]) == ("live", ERASED)
    assert (heads[100]["user_id"], heads[100]["title"]) == ("bob", "t")
    assert heads[100]["access_group"] == GROUP.id
    assert (heads[90]["state"], heads[90]["protected_by"]) == ("superseded", ERASED)
    # The scrubbed older version does not displace the head; nothing ended.
    head = cb.current([*fakes.heads, *(cb.stored_head(h) for h in heads.values())])
    assert head is not None and head.content_version == 100
    assert "pass_marks" not in _tables(fakes)


async def test_a_scrub_of_a_withdrawn_version_keeps_it_withdrawn(fakes: _Fakes) -> None:
    live = _head(100, cb.head_version(1, 1))
    # Another writer's batch that did not land named the person.
    withdrawn = _head(200, cb.head_version(2, 0), "withdrawn", published_by="human:ann")
    fakes.heads = [live, withdrawn]
    scrub = Entry(URI, Op.SCRUB, content_version=200, head={"published_by": ERASED}, erasure=True)
    assert await cw.run(_bucket(), [scrub]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert (head["content_version"], head["state"]) == (200, "withdrawn")
    assert head["published_by"] == ERASED
    assert cb.current([live, cb.stored_head(head)]) == live


async def test_an_erasure_of_a_withdrawn_version_strips_it_and_keeps_it_withdrawn(
    fakes: _Fakes,
) -> None:
    live = _head(100, cb.head_version(1, 1), user_id="bob")
    # The user's own batch that did not land, a content version above bob's live one.
    withdrawn = _head(200, cb.head_version(2, 0), "withdrawn", user_id="ann", title="t")
    fakes.heads = [live, withdrawn]
    erase = Entry(URI, Op.ERASE, content_version=200, erasure=True)
    assert await cw.run(_bucket(), [erase]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert (head["content_version"], head["state"]) == (200, "withdrawn")
    assert {c: head[c] for c in cb.ERASED_COLUMNS} == dict(cb.ERASED_COLUMNS)
    # Bob's version stays the document's head, and nothing ended.
    assert cb.current([live, withdrawn, cb.stored_head(head)]) == live
    assert "pass_marks" not in _tables(fakes)


async def test_a_restore_writes_a_live_head_and_indexes_its_version_again(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    b = _bucket()
    restore = Entry(
        URI,
        Op.RESTORE,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
    )
    assert await cw.run(b, [restore]) == [None]
    order = _tables(fakes)
    indexed = ("postings", "pair_postings", "chunk_terms")
    assert {*indexed, "term_df"} <= set(order) and "segments" not in order
    assert _inserted(fakes)["heads"][0]["state"] == "live"
    # Its marker, naming the deleted head it read, is answered before any row of it goes,
    # so a masking delete that could take those rows reads it.
    names = [n for n, _ in fakes.calls]
    assert names.index("pass_sets") < min(names.index(t) for t in indexed)
    assert dict(fakes.calls)["pass_sets"] == [
        {
            **b.ids(),
            **b.names(),
            "run": cb.RESTORES_RUN,
            "kind": cb.RESTORING,
            "doc_key": KEY,
            "content_version": 100,
            "head_version": cb.head_version(1, 1),
        }
    ]


async def test_a_restore_whose_marker_fails_sends_none_of_its_rows(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    fakes.stored = [_stored()]
    fakes.fail = "pass_sets"
    restore = Entry(
        URI,
        Op.RESTORE,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
    )
    with pytest.raises(RuntimeError, match="pass_sets insert failed"):
        await cw.run(_bucket(VECTORS), [restore])
    assert _tables(fakes) == ["log"]


async def test_a_write_supersedes_the_live_version_and_marks_the_recount(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket()
    assert await cw.run(b, [_write(over=Read(100, cb.head_version(1, 1)))]) == [None]
    heads = _inserted(fakes)["heads"]
    assert sorted(h["state"] for h in heads) == ["live", "superseded"]
    assert all(h["head_version"] == cb.head_version(2, 1) for h in heads)
    assert "pass_marks" in _tables(fakes)


async def test_a_take_back_writes_a_taken_back_head_and_marks_the_recount(
    fakes: _Fakes,
) -> None:
    fakes.heads = [
        _head(100, cb.head_version(1, 2), "superseded"),
        _head(200, cb.head_version(1, 2)),
    ]
    b = _bucket()
    take_back = Entry(URI, Op.TAKE_BACK, over=Read(200, cb.head_version(1, 2)), content_version=200)
    assert await cw.run(b, [take_back]) == [None]
    assert _tables(fakes) == ["log", "metering", "heads", "pass_marks"]
    assert "pass_sets" not in dict(fakes.calls)
    # The document has no live version left.
    assert _metered(fakes) == {cm.DOCUMENTS: -1}
    [head] = _inserted(fakes)["heads"]
    assert (head["content_version"], head["state"], head["head_version"]) == (
        200,
        cb.TAKEN_BACK,
        cb.head_version(2, 1),
    )
    assert cb.current([fakes.heads[0], cb.stored_head(head)]) is None


async def test_a_take_back_of_a_version_since_superseded_is_moved_and_writes_nothing(
    fakes: _Fakes,
) -> None:
    fakes.heads = [
        _head(200, cb.head_version(1, 3), "superseded"),
        _head(300, cb.head_version(1, 3)),
    ]
    b = _bucket()
    # Built on V2's head before V3 superseded it, or on V3's head but naming V2.
    stale = Entry(URI, Op.TAKE_BACK, over=Read(200, cb.head_version(1, 2)), content_version=200)
    aside = Entry(URI, Op.TAKE_BACK, over=Read(300, cb.head_version(1, 3)), content_version=200)
    assert await cw.run(b, [stale]) == [Refusal.MOVED]
    assert await cw.run(b, [aside]) == [Refusal.MOVED]
    assert _tables(fakes) == [] and b.batch == 0


async def test_a_batch_meters_its_live_documents_and_the_bytes_it_writes(
    fakes: _Fakes,
) -> None:
    """In the batch, before its heads, under the batch's deduplication token: +1 a new
    document and its text's bytes, 0 a new version's documents, -1 a deletion, +1 a
    restore, which writes no new text."""
    b = _bucket()
    assert await cw.run(b, [_write()]) == [None]
    text = len(_segment().text.encode())
    metered = _metered(fakes)
    assert (metered[cm.DOCUMENTS], metered[cm.WRITTEN_BYTES]) == (1, text)
    order = _tables(fakes)
    assert order.index("metering") < order.index("heads")
    version = _inserted(fakes)["heads"][0]["head_version"]
    assert fakes.tokens["metering"] == f"metering:7:{NS_ID}:0:{version}:0"
    fakes.calls.clear()
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    assert await cw.run(b, [_write(over=Read(100, cb.head_version(1, 1)))]) == [None]
    assert cm.DOCUMENTS not in _metered(fakes) and _metered(fakes)[cm.WRITTEN_BYTES] == text
    fakes.calls.clear()
    delete = Entry(URI, Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [delete]) == [None]
    assert _metered(fakes) == {cm.DOCUMENTS: -1}
    fakes.calls.clear()
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    restore = Entry(URI, Op.RESTORE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [restore]) == [None]
    assert _metered(fakes) == {cm.DOCUMENTS: 1}


async def test_a_deleting_head_records_when_it_landed_and_later_head_changes_keep_it(
    fakes: _Fakes,
) -> None:
    """A list of deleted documents orders them by when they were deleted, which a later
    change of the deleted version, such as a metadata edit, does not move. A restore clears
    it, as the cutover copies a live head."""
    b = _bucket()
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    before = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    delete = Entry(URI, Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [delete]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert head["state"] == "deleted" and head["deleted_at"] >= before
    fakes.calls.clear()
    gone = datetime(2026, 1, 5, 10)
    fakes.heads = [_head(100, cb.head_version(1, 2), "deleted", deleted_at=gone)]
    edit = Entry(
        URI,
        Op.METADATA,
        over=Read(100, cb.head_version(1, 2)),
        content_version=100,
        head={"title": "t"},
    )
    assert await cw.run(b, [edit]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert (head["state"], head["deleted_at"]) == ("deleted", gone)
    fakes.calls.clear()
    fakes.heads = [_head(100, cb.head_version(1, 3), "deleted", deleted_at=gone)]
    restore = Entry(URI, Op.RESTORE, over=Read(100, cb.head_version(1, 3)), content_version=100)
    assert await cw.run(b, [restore]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert (head["state"], head["deleted_at"]) == ("live", cb.HEAD_DEFAULTS["deleted_at"])


async def test_a_batch_past_its_orgs_quota_refuses_before_any_insert(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documents limit against the org's usage as this process last read it: a new
    document past it is refused by its unit and nothing is written; a deletion in the batch
    gives its document back before the batch's additions are counted; of two new documents
    with room for one, the second is refused; a new version adds no document and an erasure
    step is admitted. The check sends no statement: the batch's Postgres statements stay its
    key read and its lease re-check, and it counts nothing in `loom.org_usage_counts`."""
    sent: list[str] = []

    async def pg_statement(sql: str, *args: Any) -> Any:
        sent.append(sql)

    for name in ("fetch", "fetchrow", "fetchval", "execute", "execute_in_transaction"):
        monkeypatch.setattr(pg, name, pg_statement)

    async def read(org: str, hour: datetime) -> cm.Usage:
        sent.append("usage read")
        return cm.Usage()

    monkeypatch.setattr(content_quotas, "read", read)
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 1)
    content_quotas.seed("acme", cm.Usage(documents=1))
    b = _bucket()
    assert await cw.run(b, [_write()]) == [Refusal.QUOTA_DOCUMENTS]
    assert _tables(fakes) == [] and b.batch == 0
    assert [n for n, _ in fakes.calls] == ["heads_of", "keys"]
    fakes.heads = [_head(100, cb.head_version(1, 1), uri="doc://b")]
    delete = Entry("doc://b", Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [_write(), delete]) == [None, None]
    assert sorted(h["state"] for h in _inserted(fakes)["heads"]) == ["deleted", "live"]
    # Usage 1 of 2 once that batch committed.
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 2)
    fakes.calls.clear()
    fakes.heads = []
    assert await cw.run(b, [_write("doc://c"), _write("doc://d")]) == [
        None,
        Refusal.QUOTA_DOCUMENTS,
    ]
    assert [h["source_uri"] for h in _inserted(fakes)["heads"]] == ["doc://c"]
    # Usage 2 of 2: a new version of a live document still fits.
    fakes.calls.clear()
    fakes.heads = [_head(200, cb.head_version(1, 3))]
    assert await cw.run(b, [_write(over=Read(200, cb.head_version(1, 3)))]) == [None]
    assert [n for n, _ in fakes.calls if n in ("keys", "recheck")] == ["keys", "recheck"]
    fakes.calls.clear()
    fakes.heads = [_head(100, cb.head_version(1, 2))]
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    assert await cw.run(b, [erase]) == [None]
    assert sent == []


async def test_a_batch_counts_toward_its_orgs_quota_once_it_commits(
    fakes: _Fakes,
) -> None:
    """A batch whose insert fails counts nothing, so its retry is checked as it was; one
    that commits counts its document and its bytes until the next read."""
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 10)
    content_quotas.seed("acme", cm.Usage(documents=9))
    fakes.fail = "segments"
    b = _bucket()
    with pytest.raises(RuntimeError):
        await cw.run(b, [_write()])
    assert content_quotas._of("acme").usage == cm.Usage(documents=9)
    assert await cw.run(b, [_write()]) == [None]
    size = cm.entry_bytes(_write())
    assert content_quotas._of("acme").usage == cm.Usage(10, size, size)
    assert await cw.run(b, [_write("doc://b")]) == [Refusal.QUOTA_DOCUMENTS]


_WRITTEN = cm.Usage(documents=10, written_bytes=cm.entry_bytes(_write()))
_DELETE = Entry("doc://b", Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)


@pytest.mark.parametrize(
    ("entry", "seeded", "landed", "usage_after", "next_write"),
    [
        # The read counts the new document and its bytes already.
        pytest.param(
            _write(), cm.Usage(documents=9), _WRITTEN, _WRITTEN, Refusal.QUOTA_DOCUMENTS, id="write"
        ),
        # The read still counts the deleted document.
        pytest.param(
            _DELETE,
            cm.Usage(documents=10),
            cm.Usage(documents=10),
            cm.Usage(documents=9),
            None,
            id="delete",
        ),
    ],
)
async def test_a_read_that_lands_while_a_batch_commits_gets_only_its_fall_in_documents(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    entry: Entry,
    seeded: cm.Usage,
    landed: cm.Usage,
    usage_after: cm.Usage,
    next_write: Refusal | None,
) -> None:
    """The read due at the batch's check runs beside its commit, so it may count the batch's
    `metering` rows or not. Once it lands, the batch adds no document or byte to it and a
    deletion still takes its document off: both err toward admitting, so an org at its
    documents limit that deletes a document has room for a new one."""
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 10)
    # The deletion's live head; the write's document is new.
    fakes.heads = [_head(100, cb.head_version(1, 1), uri="doc://b")]
    content_quotas.seed("acme", seeded)
    content_quotas._of("acme").due = 0.0
    metered = asyncio.Event()
    insert = shard_writes.insert

    async def read(org: str, hour: datetime) -> cm.Usage:
        await metered.wait()
        return landed

    async def heads_after_the_read(c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            await content_quotas._of("acme").reading
        await insert(c, table, rows, token)
        if table == "metering":
            metered.set()

    monkeypatch.setattr(content_quotas, "read", read)
    monkeypatch.setattr(shard_writes, "insert", heads_after_the_read)
    b = _bucket()
    assert await cw.run(b, [entry]) == [None]
    assert content_quotas._of("acme").usage == usage_after
    assert await cw.run(b, [_write("doc://c")]) == [next_write]


async def test_the_byte_quota_refuses_a_write_and_admits_a_deletion(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_org_max_bytes", 10)
    content_quotas.seed("acme", cm.Usage(stored_bytes=10))
    fakes.heads = [_head(100, cb.head_version(1, 1), uri="doc://b")]
    delete = Entry("doc://b", Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(_bucket(), [_write(), delete]) == [Refusal.QUOTA_STORED_BYTES, None]


async def test_a_batchs_statements_send_none_of_its_callers_quota_key(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer's statements are its own work (docs/architecture/content-shards.md#metering):
    a synchronous write's batch, run in its caller's task, sends no quota key, so a shard
    whose search service is its writer's meters none of them as the caller's search CPU."""
    keys: list[tuple[str, str]] = []
    heads_of, insert = shard_writes.heads_of, shard_writes.insert

    async def read(c: Any, o: int, n: int, k: Any) -> list[StoredHead]:
        keys.append(("heads_of", ch.query_settings().get("quota_key", "")))
        return await heads_of(c, o, n, k)

    async def write(c: Any, table: str, rows: Any, token: str = "") -> None:
        keys.append((table, ch.query_settings().get("quota_key", "")))
        await insert(c, table, rows, token)

    monkeypatch.setattr(shard_writes, "heads_of", read)
    monkeypatch.setattr(shard_writes, "insert", write)
    token = ch.quota_key_var.set("acme:ana")
    try:
        assert await cw.run(_bucket(), [_write()]) == [None]
        assert ch.query_settings()["quota_key"] == "acme:ana"
    finally:
        ch.quota_key_var.reset(token)
    assert "heads" in {t for t, _ in keys} and {k for _, k in keys} == {""}


async def test_a_write_queues_its_chunks_under_the_models_of_the_cached_directory_row(
    fakes: _Fakes,
) -> None:
    # The take read a row serving `a`; a switch to `b` started since, and `c` is retired.
    b = _bucket()
    switching = Directory(**{**DIRECTORY.__dict__, "models": ("a", "b", "c"), "retired": ("c",)})
    fakes.cached = {"team": switching}
    assert await cw.run(b, [_write()]) == [None]
    queued = sorted(r["model"] for r in _inserted(fakes)["embed_queue"])
    assert queued == ["a", "b"] and b.entry is switching
    # A row of another generation leaves the take's: the head guard decides.
    moved = Directory(**{**DIRECTORY.__dict__, "generation": 4, "models": ("z",)})
    fakes.cached = {"team": moved}
    await cw.run(b, [_write("doc://b")])
    assert b.entry is switching


async def test_a_write_counts_each_chunk_it_inserts_without_a_vector_under_each_model(
    fakes: _Fakes,
) -> None:
    """+1 a chunk and model in the namespace's `metering` count of chunks without a vector,
    in the batch that queues it, before its head."""
    switching = Directory(**{**DIRECTORY.__dict__, "models": ("a", "b")})
    fakes.cached = {"team": switching}
    two = (_segment(), Segment(chunk=1, chunk_count=2, window_start=0, window_end=4, text="next"))
    first = Segment(chunk=0, chunk_count=2, window_start=0, window_end=25, text=two[0].text)
    entry = replace(_write(), segments=(first, two[1]), contexts=("", ""))
    assert await cw.run(_bucket(switching), [entry]) == [None]
    rows = _inserted(fakes)
    assert len(rows["embed_queue"]) == 4
    counted = {
        (r["metric"], r["value"], r["ns_id"], r["namespace"])
        for r in rows["metering"]
        if r["metric"].startswith(unembedded_metric(""))
    }
    assert counted == {
        (unembedded_metric("a"), 2, NS_ID, "team"),
        (unembedded_metric("b"), 2, NS_ID, "team"),
    }
    order = _tables(fakes)
    assert order.index("metering") < order.index("heads")


async def test_a_write_outside_its_orgs_embedding_cap_queues_nothing_and_still_counts(
    fakes: _Fakes,
) -> None:
    """The cap's window reads when the upstream changed the document; its sources, the
    write's source (the zero id for a direct write). A chunk outside it is never queued for
    the embedder, and counts as a chunk without a vector, which a search's coverage names."""
    old = datetime(2020, 1, 1, tzinfo=UTC)
    embed_controls.set_controls("acme", embed_controls.Controls(window_days=30))
    try:
        assert await cw.run(_bucket(), [_write(changed_at=old)]) == [None]
        rows = _inserted(fakes)
        assert "embed_queue" not in rows
        assert _metered(fakes)[unembedded_metric(DIRECTORY.models[0])] == 1
        fakes.calls.clear()
        assert await cw.run(_bucket(), [_write("doc://new")]) == [None]
        assert len(_inserted(fakes)["embed_queue"]) == 1
        embed_controls.set_controls("acme", embed_controls.Controls(sources=frozenset()))
        fakes.calls.clear()
        assert await cw.run(_bucket(), [_write("doc://other")]) == [None]
        assert "embed_queue" not in _inserted(fakes)
    finally:
        embed_controls.clear_controls("acme")


async def test_a_write_under_a_row_that_names_no_model_writes_nothing(fakes: _Fakes) -> None:
    b = _bucket(Directory(**{**DIRECTORY.__dict__, "models": ()}))
    with pytest.raises(content_directory.NamespaceNotPlaced):
        await cw.run(b, [_write()])
    assert _tables(fakes) == []


async def test_a_refused_batch_writes_nothing(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1), tags=["source:crm"])]
    fakes.holds = [_hold_row(("source", "crm"))]
    b = _bucket()
    delete = Entry(URI, Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [delete]) == [Refusal.HELD]
    assert _tables(fakes) == [] and b.batch == 0
    fakes.holds = fakes.holds * (MAX_ACTIVE_HOLDS + 1)
    assert await cw.run(b, [delete]) == [Refusal.HOLDS_UNREADABLE]


async def test_a_lost_lease_answers_outcome_unknown_after_the_head_and_its_recount_mark(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.renewed = False
    b = _bucket()
    with pytest.raises(cw.OutcomeUnknown) as e:
        await cw.run(b, [_write(over=Read(100, cb.head_version(1, 1)))])
    assert e.value.extra["reason"] == "outcome_unknown" and e.value.extra["outcome_unknown"]
    assert b.key not in cw._writers.buckets and b.lease.lost
    names = [n for n, _ in fakes.calls]
    assert names.index("heads") < names.index("pass_marks") < names.index("recheck")
    assert [s for n, s in fakes.calls if n == "recheck"] == [b.name]


async def test_a_late_renewal_refuses_the_batch_and_keeps_the_bucket(fakes: _Fakes) -> None:
    b = _bucket()
    b.lease._renewed = time.monotonic() - b.lease.ttl_s  # half the TTL passed with none
    with pytest.raises(cw.WriterStarting):
        await cw.run(b, [_write()])
    assert cw.held_bucket("acme", "team", 0) is b and _tables(fakes) == []
    b.lease.renewal_landed(time.monotonic())
    assert await cw.run(b, [_write()]) == [None]


def _stale(lease: leases.RowLease) -> None:
    """No renewal of `lease` has landed for half its TTL."""
    lease._renewed = time.monotonic() - lease.ttl_s


async def test_a_lease_gone_stale_by_the_log_write_sends_no_log_and_no_shard_insert(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _bucket()
    assert await cw.run(b, [_write()]) == [None]
    fakes.calls.clear()
    read_keys = source_keys.batch_keys

    async def stalled(*a: Any, **k: Any) -> Any:
        # The holder's loop stalls in step 2, past half the TTL with no renewal.
        found = await read_keys(*a, **k)
        _stale(b.lease)
        return found

    monkeypatch.setattr(source_keys, "batch_keys", stalled)
    with pytest.raises(cw.WriterStarting):
        await cw.run(b, [_write()])
    assert "keys" in [n for n, _ in fakes.calls] and _tables(fakes) == []
    assert b.unclosed is None and cw.held_bucket("acme", "team", 0) is b
    # After a renewal, the next batch takes the number the refused one did not use, and its
    # row says the batch before it landed.
    monkeypatch.setattr(source_keys, "batch_keys", read_keys)
    b.lease.renewal_landed(time.monotonic())
    assert await cw.run(b, [_write()]) == [None]
    [log] = _logs(fakes)
    assert (log.head_version, log.prev_landed) == (cb.head_version(2, 2), True)


async def test_a_log_attempt_retried_after_the_lease_went_stale_is_not_sent(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _bucket()
    sent: list[batch_logs.Log] = []

    async def cut_then_retried(_c: Any, log: batch_logs.Log) -> None:
        ch._check_attempt()
        sent.append(log)
        # The answer is cut, and the lease goes stale before the client's retry.
        _stale(b.lease)
        ch._check_attempt()
        sent.append(log)

    monkeypatch.setattr(batch_logs, "write", cut_then_retried)
    with pytest.raises(cw.WriterStarting):
        await cw.run(b, [_write()])
    assert len(sent) == 1 and _tables(fakes) == []


async def test_a_take_under_a_lost_lease_sends_no_closing_record(fakes: _Fakes) -> None:
    b = _bucket()
    b.epoch = 5
    at = cb.head_version(3, 7)
    payload = cb.payload({"heads": [{**_head_row(200, "live"), "head_version": at}]})
    last = batch_logs.Log(7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC))
    b.lease.lost = True
    with pytest.raises(cw.WriterStarting):
        await cw.close_batch(b, "shard", last, 3)  # type: ignore[arg-type]
    assert _logs(fakes) == []


def _epochs(monkeypatch: pytest.MonkeyPatch, own: int, top: int) -> None:
    async def epochs(_c: Any, _o: int, _n: int, _b: int) -> shard_writes.Epochs:
        return shard_writes.Epochs(own, top)

    monkeypatch.setattr(shard_writes, "epochs", epochs)


async def test_a_take_that_cannot_end_the_newest_epoch_inserts_no_epoch_of_its_own(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Epoch 3 holds no row: its closing row comes before the take's epoch, so a take refused
    # there reads the same epochs again.
    b = _bucket()
    _epochs(monkeypatch, own=3, top=9)
    at = cb.head_version(1, 4)
    fakes.newest = batch_logs.Log(7, NS_ID, "acme", 0, at, "closing", True, "{}", datetime.now(UTC))
    _stale(b.lease)
    with pytest.raises(cw.WriterStarting):
        await cw._open_epoch(b, "shard")  # type: ignore[arg-type]
    assert _tables(fakes) == []
    b.lease.renewal_landed(time.monotonic())
    await cw._open_epoch(b, "shard")  # type: ignore[arg-type]
    assert _tables(fakes) == ["log", "writer_epochs"] and b.epoch == 10
    [closing] = _logs(fakes)
    assert (closing.kind, closing.head_version, closing.prev_landed, closing.payload) == (
        "closing",
        cb.head_version(3, 0),
        True,
        "{}",
    )


async def test_a_release_under_a_stale_lease_writes_no_closing_record_and_releases_the_row(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    released: list[str] = []

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.name)
        return True

    monkeypatch.setattr(leases, "release_writer_row", release_row)
    b = _bucket()
    _stale(b.lease)
    await cw.release(b)
    assert _logs(fakes) == [] and released == [b.name]
    assert f"content writer {b.name}: closing record not written: lease not held" in caplog.text


async def test_one_writer_row_renews_by_its_own_nonce(lease_row_table: FakeLeaseRows) -> None:
    lease = leases.RowLease(cw.lease_name(7, NS_ID, 0), ttl_s=30)
    lease_row_table.seed(lease.name, lease.holder)
    lease_row_table.rows[lease.name]["nonce"] = lease.nonce
    assert await leases.renew_writer_row(lease) and not lease.lost
    # Another take replaced the row: the renewal finds nothing and the lease is lost.
    lease_row_table.seed(lease.name, "other:1:x")
    assert not await leases.renew_writer_row(lease) and lease.lost
    assert lease_row_table.sent == ["renew", "renew"]


async def test_a_failed_log_writes_nothing_and_burns_its_number(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_a: Any) -> None:
        raise BackendUnavailableError("the cell's ClickHouse refused the insert")

    monkeypatch.setattr(batch_logs, "write", refused)
    b = _bucket()
    with pytest.raises(BackendUnavailableError):
        await cw.run(b, [_write()])
    assert _tables(fakes) == [] and b.batch == 1 and not b.prev_landed
    # Nothing reached the shard, so there is nothing to close.
    assert b.unclosed is None


# A row insert that fails raises its error, the heads unsent; a head insert that fails may
# have landed, so it answers outcome_unknown.
@pytest.mark.parametrize(
    ("failing", "answer"), [("segments", RuntimeError), ("heads", cw.OutcomeUnknown)]
)
async def test_the_holder_closes_its_own_batch_that_did_not_land_before_the_next(
    fakes: _Fakes, failing: str, answer: type[Exception]
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.fail = failing
    b = _bucket()
    over = Read(100, cb.head_version(1, 1))
    with pytest.raises(answer):
        await cw.run(b, [_write(over=over)])
    assert b.unclosed is not None and not b.prev_landed
    failed_at = b.unclosed.at
    new = next(h for h in b.unclosed.heads if h["state"] == "live")
    # The superseded version keeps its head; the new one has none.
    fakes.held = {(KEY, 100): cb.head_version(1, 1)}
    fakes.calls.clear()
    assert await cw.run(b, [_write("doc://b")]) == [None]
    logs = _logs(fakes)
    assert [(log.head_version, log.prev_landed) for log in logs] == [
        (cb.head_version(2, 2), False),
        (cb.head_version(2, 3), True),
    ]
    assert cb.rows_of(logs[0].payload)["heads"][0]["state"] == "withdrawn"
    [withdrawn] = [v for n, v in fakes.calls if n == "heads"][0]
    assert (withdrawn["content_version"], withdrawn["state"]) == (
        new["content_version"],
        "withdrawn",
    )
    assert withdrawn["head_version"] == cb.head_version(2, 2) > failed_at
    names = [n for n, _ in fakes.calls]
    assert names.index("pass_marks") < names.index("heads_of")
    assert b.unclosed is None and b.prev_landed


async def test_a_retried_write_seals_a_content_version_past_the_attempt_it_withdrew(
    fakes: _Fakes,
) -> None:
    # V1 was written under a clock ahead of this writer's, so a new version over it takes
    # V1's content version plus one.
    ahead = time.time_ns() + 10**15
    fakes.heads = [_head(ahead, cb.head_version(1, 1))]
    over = Read(ahead, cb.head_version(1, 1))
    # The postings insert fails once the segments landed: no head is sent.
    fakes.fail = "postings"
    b = _bucket()
    with pytest.raises(RuntimeError):
        await cw.run(b, [_write(over=over)])
    [sealed] = [v for n, v in fakes.calls if n == "segments"]
    failed = sealed[0]["content_version"]
    assert failed == ahead + 1
    # The next batch closes that one with a withdrawn head, which step 1 then reads. The
    # superseded version keeps its head; the new one has none.
    fakes.held = {(KEY, ahead): cb.head_version(1, 1)}
    assert await cw.run(b, [_write("doc://b")]) == [None]
    [withdrawn] = next(v for n, v in fakes.calls if n == "heads")
    assert (withdrawn["content_version"], withdrawn["state"]) == (failed, "withdrawn")
    fakes.heads.append(cb.stored_head(withdrawn))
    fakes.calls.clear()
    # The retry seals and heads a version of its own, never the withdrawn one again.
    assert await cw.run(b, [_write(over=over)]) == [None]
    rows = _inserted(fakes)
    [live] = [h for h in rows["heads"] if h["state"] == "live"]
    assert live["content_version"] == failed + 1
    assert {r["content_version"] for r in rows["segments"]} == {failed + 1}


@pytest.mark.parametrize("state", ["withdrawn", cb.TAKEN_BACK])
async def test_a_write_that_read_no_head_seals_past_every_version_with_a_head_row(
    fakes: _Fakes, state: str
) -> None:
    ahead = time.time_ns() + 10**15
    fakes.heads = [_head(ahead, cb.head_version(1, 1), state)]
    b = _bucket()
    assert await cw.run(b, [_write()]) == [None]
    [live] = _inserted(fakes)["heads"]
    assert (live["content_version"], live["state"]) == (ahead + 1, "live")


async def test_a_release_closes_a_batch_that_did_not_land_then_writes_its_record(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    released: list[str] = []

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.name)
        return True

    monkeypatch.setattr(leases, "release_writer_row", release_row)
    fakes.fail = "heads"
    b = _bucket()
    with pytest.raises(cw.OutcomeUnknown):
        await cw.run(b, [_write()])
    fakes.calls.clear()
    await cw.release(b)
    logs = _logs(fakes)
    assert [(log.kind, log.head_version, log.prev_landed) for log in logs] == [
        ("batch", cb.head_version(2, 2), False),
        ("closing", cb.head_version(2, 2), True),
    ]
    assert [v[0]["state"] for n, v in fakes.calls if n == "heads"] == ["withdrawn"]
    assert "pass_marks" in _tables(fakes)
    assert released == [b.name] and b.key not in cw._writers.buckets


async def _unreadable(*_a: Any) -> ch.ContentShardClient:
    raise BackendUnavailableError("the shard cannot be read")


@pytest.mark.parametrize("by", ["release", "hand_over"])
async def test_a_release_that_cannot_read_its_unanswered_sends_raises_and_stops_the_renewals(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    renewed: list[str] = []
    let_go: list[str] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        renewed.extend(h.name for h in held)
        return {h.name for h in held}

    async def let_row_go(lease: leases.RowLease, *_a: Any) -> int:
        let_go.append(lease.name)
        return 41

    monkeypatch.setattr(cw, "_shard", _unreadable)
    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(leases, "release_writer_row", let_row_go)
    monkeypatch.setattr(leases, "hand_over_writer_row", let_row_go)
    b = _bucket()
    b.unanswered = cw._Unanswered(["q1"], time.monotonic())
    with pytest.raises(BackendUnavailableError):
        if by == "release":
            await cw.release(b)
        else:
            await cw.hand_over(b.name, "next", uuid.uuid4(), HOLDER_ADDRESS)
    # Neither released nor handed over, the row expires unrenewed: its next take waits the
    # TTL plus the send bound, past any send still running.
    await cw.renew_once()
    assert let_go == [] and renewed == []
    assert b.key not in cw._writers.buckets and cw.held_bucket(*b.key) is None


async def test_a_failed_head_insert_answers_outcome_unknown_and_a_failed_close_writer_starting(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    fakes.fail = "heads"
    b = _bucket()
    first = cw.write("acme", "team", 0, [_write()], sync=False)
    second = cw.write("acme", "team", 0, [_write("doc://b")], sync=False)
    answers = await asyncio.gather(first, second, return_exceptions=True)
    assert [type(a) for a in answers] == [cw.OutcomeUnknown, cw.OutcomeUnknown]
    line = f"content writer {b.name}: head insert failed: RuntimeError: heads insert failed"
    assert line in caplog.text
    # The close of that batch fails the same way before the next batch sends anything:
    # that batch answers writer_starting, as none of its entries was sent.
    fakes.fail = "heads"
    fakes.calls.clear()
    with pytest.raises(cw.WriterStarting) as e:
        await cw.run(b, [_write("doc://c")])
    assert isinstance(e.value.__cause__, cw.OutcomeUnknown)
    assert isinstance(e.value.__cause__.__cause__, RuntimeError)
    [close] = _logs(fakes)
    assert [h["state"] for h in cb.rows_of(close.payload)["heads"]] == ["withdrawn"] * 2
    assert "segments" not in _tables(fakes) and "heads_of" not in [n for n, _ in fakes.calls]


async def test_a_close_marks_the_recount_before_withdrawn_heads_whose_recheck_is_unanswered(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The batch's term counts may have landed without its segments and heads.
    fakes.fail = "segments"
    b = _bucket()
    with pytest.raises(RuntimeError):
        await cw.run(b, [_write()])

    async def cut(_lease: leases.RowLease) -> bool:
        raise ConnectionError("the renewal was cut")

    # The close's withdrawn heads land, and the renewal that re-checks the lease is cut.
    monkeypatch.setattr(leases, "renew_writer_row", cut)
    fakes.calls.clear()
    with pytest.raises(cw.WriterStarting):
        await cw.run(b, [_write("doc://b")])
    names = [n for n, _ in fakes.calls]
    assert names.index("pass_marks") < names.index("log") < names.index("heads")
    assert b.unclosed is None and cw.held_bucket("acme", "team", 0) is b


async def test_a_batch_whose_heads_landed_unanswered_is_closed_without_a_withdrawal(
    fakes: _Fakes,
) -> None:
    fakes.fail = "heads"
    b = _bucket()
    with pytest.raises(cw.OutcomeUnknown):
        await cw.run(b, [_write()])
    assert b.unclosed is not None
    fakes.held = {cb.version_of(h): b.unclosed.at for h in b.unclosed.heads}
    fakes.calls.clear()
    await cw.run(b, [_write("doc://b")])
    assert [log.head_version for log in _logs(fakes)] == [cb.head_version(2, 2)]
    assert [log.prev_landed for log in _logs(fakes)] == [True]
    assert "pass_marks" in _tables(fakes)


async def test_a_failed_recount_mark_answers_the_write_and_the_next_batch_marks_it(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    marked = cw.mark_recount

    async def fail_once(*a: Any, **k: Any) -> None:
        monkeypatch.setattr(cw, "mark_recount", marked)
        raise RuntimeError("mark insert failed")

    monkeypatch.setattr(cw, "mark_recount", fail_once)
    b = _bucket()
    # The heads landed: the write is answered, its re-check and sync entries ran.
    assert await cw.run(b, [_write(over=Read(100, cb.head_version(1, 1)))]) == [None]
    assert "recheck" in [n for n, _ in fakes.calls] and b.prev_landed
    assert b.unclosed is not None
    line = f"content writer {b.name}: recount mark failed: RuntimeError: mark insert failed"
    assert line in caplog.text
    fakes.held = {cb.version_of(h): b.unclosed.at for h in b.unclosed.heads}
    fakes.calls.clear()
    assert await cw.run(b, [_write("doc://b")]) == [None]
    names = [n for n, _ in fakes.calls]
    # Closed with its mark and no withdrawal, before the next batch reads its heads.
    assert names.index("pass_marks") < names.index("heads_of")
    assert [log.head_version for log in _logs(fakes)] == [cb.head_version(2, 2)]
    assert b.unclosed is None


async def test_a_sync_entries_insert_that_fails_after_the_commit_answers_the_batch(
    fakes: _Fakes, caplog: pytest.LogCaptureFixture
) -> None:
    """Once the heads landed and the re-check passed, the batch is committed: a sync
    entries insert that fails is logged, and the batch answers its results. The source's
    cursor stays behind entries that landed, and its next sync sends them again."""
    fakes.fail = "sync_entries"
    b = _bucket()
    assert await cw.run(b, [_write(sync=({"entry": "e"},))]) == [None]
    names = [n for n, _ in fakes.calls]
    assert names.index("heads") < names.index("recheck") and "sync_entries" not in names
    assert b.prev_landed and b.unclosed is None
    line = "sync entries insert failed: RuntimeError: sync_entries insert failed"
    assert f"content writer {b.name}: {line}" in caplog.text
    # Nothing is left to close: the next batch writes its own rows alone.
    fakes.calls.clear()
    assert await cw.run(b, [_write("doc://b")]) == [None]
    assert [log.kind for log in _logs(fakes)] == ["batch"] and "pass_marks" not in _tables(fakes)


async def test_a_batch_of_sync_entries_alone_raises_when_their_insert_fails(
    fakes: _Fakes,
) -> None:
    """Fails when the failure is only logged: a turn that changed only its maps writes its
    cursor head once the batch answers (`content_documents.put_sync`), and nothing else of
    the batch landed."""
    fakes.fail = "sync_entries"
    turn = ({"source_id": DIRECT, "entry": "e", "member": "m"},)
    with pytest.raises(RuntimeError, match="sync_entries insert failed"):
        await cw.run(_bucket(), [Entry("sync:s", Op.SYNC, sync=turn)])


async def test_a_release_and_a_renewal_that_fail_log_the_errors_type_and_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure line names the error's type beside its message, so one with no message,
    as a TimeoutError has none, still says what failed."""
    b = _bucket()

    async def release(_b: cw.Bucket, **_k: Any) -> None:
        raise ConnectionResetError("reset by peer")

    async def renew(_held: list[leases.RowLease]) -> set[str]:
        cw._writers.buckets.clear()  # the loop's last tick
        raise TimeoutError

    monkeypatch.setattr(cw, "release", release)
    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(cw, "_ttl", lambda: 0.006)
    await cw._release_quietly(b)
    await asyncio.wait_for(cw._renew_loop(), 1)
    assert [r.getMessage() for r in caplog.records] == [
        f"content writer {b.name}: release failed: ConnectionResetError: reset by peer",
        "content writer renewal failed: TimeoutError: ",
    ]


@pytest.mark.parametrize("landed", [True, False])
async def test_a_take_closes_the_newest_batch_below_its_epoch(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    b = _bucket()
    _epochs(monkeypatch, own=4, top=4)
    # Epoch 3's holder died with a batch unclosed; epoch 4's died before closing it.
    at = cb.head_version(3, 7)
    new = _head_row(200, "live")
    old = _head_row(100, "superseded")
    payload = cb.payload({"heads": [{**new, "head_version": at}, {**old, "head_version": at}]})
    fakes.newest = batch_logs.Log(
        7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC)
    )
    fakes.held = {(KEY, 100): at if landed else cb.head_version(2, 1)}
    if landed:
        fakes.held[(KEY, 200)] = at
    await cw._open_epoch(b, "shard")  # type: ignore[arg-type]
    assert ("newest_below", cb.head_version(5, 0)) in fakes.calls
    withdrawn = [r for n, v in fakes.calls if n == "heads" for r in v]
    if landed:
        assert withdrawn == []
    else:
        assert [(h["content_version"], h["state"], h["head_version"]) for h in withdrawn] == [
            (200, "withdrawn", cb.head_version(5, 0))
        ]
    # After the take's epoch, the mark, then the withdrawn heads: a batch that landed has
    # none to send. Then its closing record, and epoch 4's, which holds no row.
    heads = [] if landed else ["heads"]
    assert _tables(fakes) == ["writer_epochs", "pass_marks", *heads, "log", "log"]
    closing, ended = _logs(fakes)
    assert (closing.kind, closing.head_version, closing.prev_landed) == ("closing", at, landed)
    assert cb.rows_of(closing.payload).get("heads", []) == cb.rows_of(
        cb.payload({"heads": withdrawn})
    ).get("heads", [])
    assert (ended.kind, ended.head_version, ended.prev_landed) == (
        "closing",
        cb.head_version(4, 0),
        True,
    )


async def test_a_take_after_a_batch_row_of_the_newest_epoch_writes_only_its_closing(
    fakes: _Fakes,
) -> None:
    b = _bucket()
    b.epoch = 5
    at = cb.head_version(4, 2)
    payload = cb.payload({"heads": [{**_head_row(200, "live"), "head_version": at}]})
    last = batch_logs.Log(7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC))
    fakes.held = {(KEY, 200): at}
    await cw.close_batch(b, "shard", last, 4)  # type: ignore[arg-type]
    assert [(log.kind, log.head_version) for log in _logs(fakes)] == [("closing", at)]


@pytest.mark.parametrize(("own", "ended"), [(1, []), (2, [cb.head_version(2, 0)])])
async def test_a_take_after_a_closing_row_ends_only_a_newest_epoch_with_no_row(
    fakes: _Fakes, own: int, ended: list[int]
) -> None:
    b = _bucket()
    at = cb.head_version(1, 4)
    fakes.newest = batch_logs.Log(7, NS_ID, "acme", 0, at, "closing", True, "{}", datetime.now(UTC))
    assert await cw.close_epoch(b, "shard", own, 3) is None  # type: ignore[arg-type]
    assert ("newest_below", cb.head_version(3, 0)) in fakes.calls
    assert [(log.kind, log.head_version, log.prev_landed) for log in _logs(fakes)] == [
        ("closing", v, True) for v in ended
    ]
    assert _tables(fakes) == ["log"] * len(ended)


async def test_a_take_whose_predecessors_log_expired_marks_the_recount(fakes: _Fakes) -> None:
    # No row below the take's epoch: the last batch's row left with the table's TTL, so
    # whether it landed, and its term counts with it, is unknown. Then epoch 1 is ended.
    b = _bucket()
    fakes.newest = None
    assert await cw.close_epoch(b, "shard", 1, 2) is None  # type: ignore[arg-type]
    assert _tables(fakes) == ["pass_marks", "log"]
    [closing] = _logs(fakes)
    assert (closing.kind, closing.head_version) == ("closing", cb.head_version(1, 0))


async def test_a_takes_withdrawn_heads_carry_the_placement_guard(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    guards: list[str] = []
    real_insert = shard_writes.insert

    async def guarded(c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            guards.append(ch._insert_guard_var.get())
            raise RuntimeError("refused")
        await real_insert(c, table, rows, token)

    async def still_placed(_org: str, _ns: str) -> Any:
        return DIRECTORY

    monkeypatch.setattr(shard_writes, "insert", guarded)
    monkeypatch.setattr(
        cw, "is_throw_if_refusal", lambda e, m: m == content_placement.GUARD_MESSAGE
    )
    monkeypatch.setattr(cw.content_directory, "read_for_write", still_placed)
    b = _bucket()
    b.epoch = 5
    at = cb.head_version(3, 7)
    payload = cb.payload({"heads": [{**_head_row(200, "live"), "head_version": at}]})
    last = batch_logs.Log(7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC))
    with pytest.raises(BackendUnavailableError) as e:
        await cw.close_batch(b, "shard", last, 4)  # type: ignore[arg-type]
    assert e.value.extra["reason"] == "namespace_moved"
    assert guards == [content_placement.head_guard(DIRECTORY)]
    # Refused after the recount mark: no closing record, and the next take closes it again.
    assert _tables(fakes) == ["pass_marks"] and b.key not in cw._writers.buckets


async def test_a_holder_past_the_last_batch_closes_its_epoch_and_starts_the_next(
    fakes: _Fakes,
) -> None:
    b = _bucket()
    b.batch = cb.LAST_BATCH
    assert await cw.run(b, [_write()]) == [None]
    logs = _logs(fakes)
    assert [(log.kind, log.head_version) for log in logs] == [
        ("closing", cb.head_version(2, cb.LAST_BATCH)),
        ("batch", cb.head_version(3, 1)),
    ]
    [epoch] = [v for n, v in fakes.calls if n == "writer_epochs"]
    assert epoch[0]["epoch"] == 3 and (b.epoch, b.batch) == (3, 1)
    assert _tables(fakes).index("writer_epochs") < _tables(fakes).index("segments")


async def test_a_placement_guard_refusal_reads_the_directory_again(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def guarded(_c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            assert content_placement.GUARD_MESSAGE in ch._insert_guard_var.get()
            raise RuntimeError("refused")

    async def dropping(_org: str, _ns: str) -> Any:
        raise ErasureRunningError("dropping")

    monkeypatch.setattr(shard_writes, "insert", guarded)
    monkeypatch.setattr(
        cw, "is_throw_if_refusal", lambda e, m: m == content_placement.GUARD_MESSAGE
    )
    monkeypatch.setattr(cw.content_directory, "read_for_write", dropping)
    b = _bucket()
    with pytest.raises(ErasureRunningError):
        await cw.run(b, [_write()])
    assert b.key not in cw._writers.buckets


def test_the_head_guard_admits_only_an_active_row_at_the_writers_generation() -> None:
    plain = content_placement.head_guard(DIRECTORY)
    erasure = content_placement.head_guard(DIRECTORY, erasure=True)
    assert "state IN ('active')" in plain and "generation = 3" in plain
    assert "state IN ('active', 'draining')" in erasure
    assert content_placement.GUARD_MESSAGE in plain
    with ch.insert_guard(plain):
        assert ch._fenced_condition("t", None, 1.0).endswith(f" AND {plain}")
    assert plain not in ch._fenced_condition("t", None, 1.0)


async def test_an_erasure_steps_heads_land_on_a_moved_namespaces_source_copy_too(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until a flipped move drops its source copy, an erasure step writes its heads there
    as well, ahead of the namespace's own, under the erasure guard, which admits the
    draining copy; a write reads no move. A failure on the source copy fails the batch
    before its heads land on the namespace's shard, so the step runs again on both."""
    sent: list[tuple[Any, str]] = []
    reads: list[str] = []
    fake_insert = shard_writes.insert

    async def insert(c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            sent.append((c, ch._insert_guard_var.get()))
        await fake_insert(c, table, rows, token)

    async def draining(org: str, namespace: str, ns_id: int) -> list[ShardRange]:
        reads.append(f"{org}/{namespace}/{ns_id}")
        return list(fakes.draining)

    async def writer_client(shard_id: int) -> Any:
        if shard_id == 9:
            raise RuntimeError("shard 9 unreachable")
        return f"shard {shard_id}"

    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(cw.content_moves, "draining", draining)
    monkeypatch.setattr(cw.content_directory, "writer_client", writer_client)
    b = _bucket()
    assert await cw.run(b, [_write()]) == [None]
    assert reads == [] and [c for c, _ in sent] == ["shard"]
    sent.clear()
    fakes.draining = [ShardRange(0, 0, 5)]
    fakes.heads = [_head(100, cb.head_version(1, 2))]
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    assert await cw.run(b, [erase]) == [None]
    assert reads == [f"acme/team/{NS_ID}"]
    erasure_guard = content_placement.head_guard(DIRECTORY, erasure=True)
    assert sent == [("shard 5", erasure_guard), ("shard", erasure_guard)]
    landed = [rows for name, rows in fakes.calls if name == "heads"]
    assert landed[-1] == landed[-2] and [h["state"] for h in landed[-1]] == ["erased"]
    sent.clear()
    fakes.draining = [ShardRange(0, 0, 9)]
    with pytest.raises(RuntimeError, match="shard 9 unreachable"):
        await cw.run(b, [erase])
    assert sent == [] and [rows for name, rows in fakes.calls if name == "heads"] == landed
    # A split's source copy takes the steps of the buckets it moved alone.
    fakes.draining = [ShardRange(1, 1, 9)]
    assert await cw.run(b, [erase]) == [None]
    assert sent and {c for c, _ in sent} == {"shard"}


async def test_a_holds_kept_keys_land_on_a_moved_namespaces_source_copy_first(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until a flipped move drops its source copy, the `held_keys` rows a namespace erasure
    under a hold carries go there as well, under the erasure guard, ahead of the
    namespace's own: a failure there leaves the target lacking them, so the step's next
    run writes them on both copies, and the hold rule finds them on the source copy."""
    sent: list[tuple[Any, str]] = []
    fake_insert = shard_writes.insert

    async def insert(c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "held_keys" and rows:
            sent.append((c, ch._insert_guard_var.get()))
        await fake_insert(c, table, rows, token)

    async def writer_client(shard_id: int) -> Any:
        return f"shard {shard_id}"

    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(cw.content_directory, "writer_client", writer_client)
    fakes.draining = [ShardRange(0, 0, 5)]
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    kept = {"hold_no": 1, "wrapped_key": b"k", "doc_key": b"x" * 16, "content_version": 1}
    carry = Entry(URI, Op.CARRY, content_version=100, rows={"held_keys": (kept,)})
    assert await cw.run(_bucket(), [carry]) == [None]
    erasure_guard = content_placement.head_guard(DIRECTORY, erasure=True)
    assert [c for c, _ in sent] == ["shard 5", "shard"]
    assert sent[0][1] == erasure_guard and erasure_guard not in sent[1][1]


async def test_an_unanswered_send_blocks_the_bucket_until_it_can_no_longer_run(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([False, False, True])
    asked: list[list[str]] = []

    async def over(_c: Any, ids: list[str], noticed: float) -> bool:
        asked.append(ids)
        return next(answers)

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(rmt_carry, "unanswered_over", over)
    monkeypatch.setattr(cw.asyncio, "sleep", no_sleep)
    b = _bucket()
    b.unanswered = cw._Unanswered(["q1"], time.monotonic())
    await cw.run(b, [_write()])
    assert asked == [["q1"]] * 3 and b.unanswered is None
    assert _tables(fakes)[0] == "log"


# -- leases ---------------------------------------------------------------------------------


def test_a_take_waits_the_ttl_and_send_bound_unless_a_holder_released_under_sync() -> None:
    full = settings.content_writer_lease_ttl_seconds + rmt_carry.send_bound_s()
    released = leases.WriterRow("", uuid.uuid4(), None, -1.0)
    lost = leases.WriterRow("h:1:x", uuid.uuid4(), "10.0.0.1:9", -1.0)
    assert cw.take_wait_s(released) == 0
    assert cw.take_wait_s(lost) == full
    assert cw.take_wait_s(None) == full


def test_a_take_of_a_released_row_waits_under_local_durability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pg_durability", "local")
    released = leases.WriterRow("", uuid.uuid4(), None, -1.0)
    assert cw.take_wait_s(released) > settings.content_writer_lease_ttl_seconds


def _rows(monkeypatch: pytest.MonkeyPatch, found: leases.WriterRow | None) -> list[str]:
    """Fakes of the writer row statements over one row, `found`, and of the directory read:
    the statements sent."""
    sent: list[str] = []

    async def read_for_write(_org: str, _ns: str) -> Directory:
        return DIRECTORY

    async def writer_row(_name: str) -> leases.WriterRow | None:
        sent.append("state")
        return found

    async def take_row(lease: leases.RowLease, _found: Any, address: str) -> bool:
        sent.append(f"take:{address}")
        lease.renewal_landed(time.monotonic())
        return True

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(leases, "writer_row", writer_row)
    monkeypatch.setattr(leases, "take_writer_row", take_row)
    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    return sent


def _signal_renewer(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """An event set when a take starts the renewer: its lease is held from then on."""
    holding = asyncio.Event()
    start_renewer = cw._start_renewer

    def renewing() -> None:
        holding.set()
        start_renewer()

    monkeypatch.setattr(cw, "_start_renewer", renewing)
    return holding


async def test_a_process_with_no_listener_takes_no_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _rows(monkeypatch, None)
    cw._writers.pod_address = ""
    with pytest.raises(cw.NotHolder) as e:
        await cw.take("acme", "team", 0)
    assert e.value.pod_address is None and sent == ["state"]
    # A forward has nowhere to go: the write answers writer_starting, having written nothing.
    with pytest.raises(cw.WriterStarting):
        await cw.submit(DIRECTORY, [_write()])
    assert cw._writers.buckets == {}


async def test_two_writes_of_a_bucket_take_it_once_and_another_bucket_never_waits(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _rows(monkeypatch, None)
    taken = asyncio.Event()
    real_take = cw.take

    async def slow_take(org: str, namespace: str, bucket: int) -> cw.Bucket:
        await taken.wait()
        b = await real_take(org, namespace, bucket)
        b.started, b.starts_at = True, 0.0
        return b

    monkeypatch.setattr(cw, "take", slow_take)
    other = _bucket(TWO, 1)
    first = asyncio.create_task(cw.write("acme", "team", 0, [_write()]))
    second = asyncio.create_task(cw.write("acme", "team", 0, [_write("doc://b")]))
    await asyncio.sleep(0)
    # Bucket 1 is held: its write runs while bucket 0's take waits.
    assert await cw.write("acme", "team", 1, [_write("doc://c")]) == [None]
    assert other.batch == 1 and not first.done()
    taken.set()
    assert await asyncio.gather(first, second) == [[None], [None]]
    assert sent.count("take:10.0.0.1:7001") == 1 and cw._writers.taking == {}


async def test_a_write_held_past_the_start_wait_answers_writer_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_start_wait_seconds", 5.0)
    b = _bucket()
    b.started, b.starts_at = False, time.monotonic() + 60
    with pytest.raises(cw.WriterStarting) as e:
        await cw.write("acme", "team", 0, [_write()])
    assert e.value.extra["reason"] == "writer_starting" and e.value.extra["retry_after_s"] >= 55
    assert not b.started


async def test_queued_writes_share_the_batch_run_the_batch_seconds_after_the_first(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    b = _bucket()
    first = cw.write("acme", "team", 0, [_write()], sync=False)
    second = cw.write("acme", "team", 0, [_write("doc://b")], sync=False)
    assert await asyncio.gather(first, second) == [[None], [None]]
    [log] = _logs(fakes)
    assert log.head_version == cb.head_version(2, 1) and b.batch == 1
    assert len(_inserted(fakes)["heads"]) == 2


async def test_a_queued_caller_that_gives_up_leaves_the_others_their_answers(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    b = _bucket()
    gone = asyncio.create_task(cw.write("acme", "team", 0, [_write()], sync=False))
    kept = asyncio.create_task(cw.write("acme", "team", 0, [_write("doc://b")], sync=False))
    await asyncio.sleep(0.01)
    gone.cancel()
    assert await kept == [None]
    assert b.flusher is not None and b.flusher.exception() is None


async def test_one_renewal_statement_renews_every_lease_and_a_missing_one_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[list[str]] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        sent.append([h.name for h in held])
        return {h.name for h in held[1:]}

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    first = _bucket()
    second = _bucket(bucket=1)
    await cw.renew_once()
    assert sent == [[first.name, second.name]]
    assert first.lease.lost and first.key not in cw._writers.buckets
    assert second.key in cw._writers.buckets


async def test_a_lease_taken_while_a_renewal_runs_is_left_to_the_next_tick(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers, caplog: pytest.LogCaptureFixture
) -> None:
    """A tick judges only the leases its statement carried and the process still holds. An
    operation cancelled inside its take wait releases the row the tick is renewing, then a
    write takes the bucket, and another operation its lease, before the statement answers:
    neither is dropped or marked lost. A bucket released meanwhile is not reported taken
    over."""
    sending, answered = asyncio.Event(), asyncio.Event()
    sent: list[list[str]] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        sent.append([h.name for h in held])
        sending.set()
        await answered.wait()
        return set()  # each row was taken over before the statement reached it

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    released = _bucket(bucket=2)
    cancelled = leases.RowLease(cw.lease_name(7, NS_ID, 0), ttl_s=30)
    writers.operations[("acme", "team", 0)] = cancelled
    tick = asyncio.create_task(cw.renew_once())
    await asyncio.wait_for(sending.wait(), 1)
    cw._forget(released)
    del writers.operations[("acme", "team", 0)]
    taken = _bucket()
    operation = leases.RowLease(cw.lease_name(7, NS_ID, 1), ttl_s=30)
    writers.operations[("acme", "team", 1)] = operation
    answered.set()
    await tick
    assert sent == [[released.name, cancelled.name]]
    assert writers.buckets == {taken.key: taken} and not taken.lease.lost
    assert not operation.lost and "taken over" not in caplog.text


async def test_an_idle_bucket_is_released_off_the_renewals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[str] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    async def release(b: cw.Bucket, **_k: Any) -> None:
        released.append(b.name)

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(cw, "release", release)
    b = _bucket()
    b.used_at = time.monotonic() - settings.content_writer_idle_release_seconds - 1
    await cw.renew_once()
    await cw.asyncio.gather(*cw._writers.releasing)
    assert released == [b.name]


@pytest.mark.parametrize("keeps", ["nothing", "queue", "training"])
async def test_a_bucket_of_an_org_a_move_fences_is_released_once_its_queue_is_empty(
    monkeypatch: pytest.MonkeyPatch, keeps: str
) -> None:
    """A move of the org between cells waits for these releases before its ClickHouse
    fence, so a training check waiting for its interval does not hold one: `release` stops
    it. An unfenced bucket's training still holds its."""
    released: list[str] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    async def release(b: cw.Bucket, **_k: Any) -> None:
        released.append(b.name)

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(cw, "release", release)
    monkeypatch.setattr(org_registry, "fenced", lambda org: org == DIRECTORY.org)
    b = _bucket()
    other = _bucket(replace(DIRECTORY, org="other"), bucket=1)
    other.used_at = time.monotonic() - settings.content_writer_idle_release_seconds - 1
    training = asyncio.ensure_future(asyncio.sleep(600))
    other.training = training
    if keeps == "queue":
        b.queue.append(object())  # type: ignore[arg-type]
    if keeps == "training":
        b.training = training
    try:
        await cw.renew_once()
        await cw.asyncio.gather(*cw._writers.releasing)
    finally:
        training.cancel()
    assert released == ([] if keeps == "queue" else [b.name])


async def test_a_shut_gate_alone_lets_no_bucket_go(monkeypatch: pytest.MonkeyPatch) -> None:
    """The content passes take nothing while the cell gate is shut, but a writer keeps its
    buckets: a gate that shuts for every org must not release every lease of the process."""
    released: list[str] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    async def release(b: cw.Bucket, **_k: Any) -> None:
        released.append(b.name)

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(cw, "release", release)
    monkeypatch.setattr(org_registry, "gate_shut", lambda: True)
    _bucket()
    await cw.renew_once()
    await cw.asyncio.gather(*cw._writers.releasing)
    assert released == []


async def test_shutdown_releases_every_lease_at_once_within_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    async def release(b: cw.Bucket, **_k: Any) -> None:
        started.append(b.name)
        await asyncio.sleep(0 if b.bucket else 60)  # bucket 0 never finishes

    monkeypatch.setattr(cw, "release", release)
    monkeypatch.setattr(cw, "SHUTDOWN_RELEASE_S", 0.2)
    buckets = [_bucket(bucket=i) for i in range(5)]
    began = time.monotonic()
    await cw.shut_down()
    assert time.monotonic() - began < 1
    assert sorted(started) == sorted(b.name for b in buckets)


def test_the_sweep_keeps_writer_rows_and_the_release_writes_the_released_form() -> None:
    assert f"NOT starts_with(name, '{leases.WRITER_PREFIX}')" in leases.ROW_SWEEP
    assert leases.WRITER_PREFIX == f"{cw.WRITER_LEASE}:"
    assert "holder = ''" in leases.WRITER_RELEASE and "pod_address = NULL" in leases.WRITER_RELEASE
    assert "unnest($1::text[], $2::uuid[])" in leases.WRITER_RENEW


# -- the batch log ---------------------------------------------------------------------------


def _log() -> batch_logs.Log:
    return batch_logs.Log(
        7, NS_ID, "acme", 0, cb.head_version(2, 1), "batch", True, "{}", datetime.now(UTC)
    )


async def test_the_log_insert_is_waited_on_the_cells_table_under_its_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    class Cell:
        async def insert(self, table: str, rows: Any, settings: Mapping[str, Any]) -> None:
            sent.append((table, dict(settings)))

    await batch_logs.write(Cell(), _log())  # type: ignore[arg-type]
    [(table, used)] = sent
    assert table == "loom.content_batch_logs"
    assert used["async_insert"] == 1 and used["wait_for_async_insert"] == 1
    assert used["insert_deduplication_token"] == _log().token()


def test_a_batch_log_row_names_its_org() -> None:
    """A move between cells finds an org's batch log rows by its name (cells.md)."""
    b = _bucket()
    row = cw._log_row(b, cb.head_version(2, 1), "batch", True, "{}")
    assert row.org == DIRECTORY.org and row.row()["org"] == DIRECTORY.org


def test_the_batch_log_section_states_which_rows_a_replay_skips() -> None:
    # content-backup-restore's replay applies this rule to rows a holder past its lease
    # landed.
    page = Path(__file__).resolve().parents[2] / "docs/architecture/content-writers.md"
    section = page.read_text().split("## The batch log\n", 1)[1].split("\n## ", 1)[0]
    text = " ".join(section.split())
    assert "A closing row ends its epoch" in text
    assert "one at batch 0 of the bucket's newest epoch when that epoch holds no row" in text
    assert (
        "a batch row above the lowest closing row of its epoch was written by a holder past "
        "its lease"
    ) in text
    assert "A replay skips it." in text


@pytest.mark.parametrize(
    ("engine", "replicas", "starts"),
    [
        ("SharedMergeTree", 0, True),
        ("ReplicatedMergeTree", 2, True),
        ("ReplicatedMergeTree", 1, False),
        ("MergeTree", 0, False),
    ],
)
async def test_a_writer_starts_only_on_a_log_that_outlives_a_server(
    engine: str, replicas: int, starts: bool
) -> None:
    class Cell:
        async def query_all(self, sql: str, params: Any) -> list[dict[str, Any]]:
            return [{"engine": engine, "replicas": replicas}]

    if starts:
        assert await batch_logs.check_replicated(Cell()) == engine  # type: ignore[arg-type]
    else:
        with pytest.raises(batch_logs.LogNotReplicated):
            await batch_logs.check_replicated(Cell())  # type: ignore[arg-type]


# -- forwarding and handover -----------------------------------------------------------------


def _through(
    monkeypatch: pytest.MonkeyPatch,
    app: Any = None,
    *,
    handler: Callable[..., Any] | None = None,
) -> None:
    """The writer client's requests sent to `app` in process, or answered by `handler`. An
    error `app` raises reaches the client."""
    transport = httpx.ASGITransport(app=app) if handler is None else httpx.MockTransport(handler)
    monkeypatch.setattr(
        writer_client.httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=transport),
    )


def _as_holder(holder: cw._Writers) -> Any:
    """The listener app of another process, whose writers are `holder`."""
    app = writer_listener.listener_app()

    async def other_process(scope: Any, receive: Any, send: Any) -> None:
        sender = cw._writers
        cw._writers = holder
        try:
            await app(scope, receive, send)
        finally:
            cw._writers = sender

    return other_process


def _listener_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == writer_listener.log.name]


async def test_the_listener_refuses_a_request_without_its_secret_and_a_bucket_it_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    transport = httpx.ASGITransport(app=writer_listener.listener_app())
    body = {"org": "acme", "namespace": "team", "bucket": 0, "sync": True, "entries": []}
    path = writer_client.WRITE_PATH
    async with httpx.AsyncClient(transport=transport, base_url="http://writer") as client:
        assert (await client.post(path, json=body)).status_code == 401
        wrong = {"authorization": "Bearer extractor-token"}
        assert (await client.post(path, json=body, headers=wrong)).status_code == 401
        ok = {"authorization": "Bearer s3cret"}
        answer = await client.post(path, json=body, headers=ok)
        assert answer.status_code == 409
        assert answer.json()["detail"]["code"] == writer_client.NOT_HOLDER
        hand = await client.post(
            writer_client.HAND_OVER_PATH,
            json={"name": "x", "holder": "h", "nonce": str(uuid.uuid4()), "pod_address": "a:1"},
        )
        assert hand.status_code == 401


async def test_a_write_for_a_bucket_another_process_holds_is_forwarded_and_written_there(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    sender = cw._writers
    cw._writers = holder
    b = _bucket()
    cw._writers = sender

    async def taken_elsewhere(_org: str, _ns: str, _bucket: int) -> cw.Bucket:
        raise cw.NotHolder(b.name, HOLDER_ADDRESS)

    monkeypatch.setattr(cw, "take", taken_elsewhere)
    _through(monkeypatch, _as_holder(holder))
    assert await cw.submit(DIRECTORY, [_write()]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert head["source_uri"] == URI and b.batch == 1 and sender.buckets == {}


async def test_a_forward_reaches_a_pod_no_allowlist_lists_and_follows_it_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The holder's pod address is on no outbound host allowlist. Fails when the allowlist
    refuses a forward or a handover request, or a redirect takes the secret elsewhere."""
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        if request.url.path == writer_client.HAND_OVER_PATH:
            return httpx.Response(307, headers={"location": "http://elsewhere.example/"})
        return httpx.Response(200, json={"results": [None]})

    _through(monkeypatch, handler=answer)
    found = await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, [_write()], sync=True)
    assert found == [None]
    lease = leases.RowLease("content-writer", ttl_s=30)
    assert await writer_client.ask_hand_over(HOLDER_ADDRESS, lease, "10.0.0.9:1") is None
    base = f"http://{HOLDER_ADDRESS}"
    assert sent == [base + writer_client.WRITE_PATH, base + writer_client.HAND_OVER_PATH]


async def test_a_forward_and_a_handover_request_pass_through_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a proxy the environment names is sent the writer's secret and the rows."""
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    proxied: list[int] = []

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)  # as built: which requests a proxy would take
            proxied.append(sum(t is not None for t in self._mounts.values()))
            self._mounts = {}
            self._transport = httpx.MockTransport(
                lambda _request: httpx.Response(
                    200, json={"results": [None], "token": 4, "wait_s": 0.0}
                )
            )

    monkeypatch.setattr(writer_client.httpx, "AsyncClient", _Client)
    await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, [_write()], sync=True)
    lease = leases.RowLease("content-writer", ttl_s=30)
    assert await writer_client.ask_hand_over(HOLDER_ADDRESS, lease, "10.0.0.9:1") == (4, 0.0)
    assert proxied == [0, 0]


async def test_a_forward_reads_a_holders_unexpected_failure_as_an_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    cw._writers, sender = holder, cw._writers
    _bucket()
    cw._writers = sender
    error = KeyError("a driver failed")

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise error

    monkeypatch.setattr(cw, "write", broken)
    _through(monkeypatch, _as_holder(holder))
    with pytest.raises(cw.OutcomeUnknown):
        await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, [_write()], sync=True)
    # At ERROR with its traceback, as the transport logs a local write's bug: no other log
    # of either process has one.
    [record] = _listener_records(caplog)
    line = "the writer listener could not answer a forward: org=acme ns=team bucket=0"
    assert record.levelno == logging.ERROR and record.getMessage() == line
    assert record.exc_info is not None and record.exc_info[1] is error
    assert "Traceback (most recent call last)" in caplog.text and ", in broken" in caplog.text
    assert "KeyError: 'a driver failed'" in caplog.text
    # A plain-text server error, which no listener answer is, reads the same.
    _through(monkeypatch, handler=lambda _r: httpx.Response(500, text="Internal Server Error"))
    with pytest.raises(cw.OutcomeUnknown):
        await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, [_write()], sync=True)


async def test_a_holder_that_does_not_accept_the_connection_answers_writer_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[httpx.Timeout] = []

    def unreachable(request: httpx.Request) -> httpx.Response:
        timeouts.append(httpx.Timeout(**request.extensions["timeout"]))
        raise httpx.ConnectTimeout("no answer", request=request)

    _through(monkeypatch, handler=unreachable)
    with pytest.raises(cw.WriterStarting):
        await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, [_write()], sync=True)
    [timeout] = timeouts
    assert timeout.connect == writer_client.CONNECT_S < (timeout.read or 0)


async def test_a_handover_on_request_stops_the_holder_and_refuses_writes_until_handed_back(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    operation = cw._writers
    cw._writers = holder
    b = _bucket()
    cw._writers = operation
    moved: list[tuple[str, str, uuid.UUID, str]] = []
    released: list[str] = []

    async def read_for_write(_org: str, _ns: str) -> Directory:
        return DIRECTORY

    async def writer_row(_name: str) -> leases.WriterRow:
        return leases.WriterRow(b.lease.holder, b.lease.nonce, HOLDER_ADDRESS, 30.0)

    async def hand_over_row(lease: leases.RowLease, to: str, nonce: uuid.UUID, address: str) -> int:
        moved.append((lease.name, to, nonce, address))
        return 41

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.name)
        return True

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(leases, "writer_row", writer_row)
    monkeypatch.setattr(leases, "hand_over_writer_row", hand_over_row)
    monkeypatch.setattr(leases, "release_writer_row", release_row)
    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    _through(monkeypatch, _as_holder(holder))
    lease = await cw.take_for_operation("acme", "team", 0)
    assert lease.token == 41 and moved == [
        (b.name, operation.holder, lease.nonce, operation.pod_address)
    ]
    # The holder stopped: its closing record went before the handover.
    assert [(log.kind, log.head_version) for log in _logs(fakes)] == [
        ("closing", cb.head_version(2, 0))
    ]
    assert holder.buckets == {} and b.stopping
    # While the operation holds the lease, a write forwarded to it answers writer_starting.
    _through(monkeypatch, _as_holder(operation))
    with pytest.raises(cw.WriterStarting):
        await writer_client.forward(operation.pod_address, "acme", "team", 0, [_write()], sync=True)
    await cw.hand_back("acme", "team", [0])
    assert released == [lease.name] and operation.operations == {}


async def test_a_handover_whose_release_fails_answers_500_and_the_holder_lets_the_row_expire(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    monkeypatch.setattr(cw, "_shard", _unreadable)
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    operation = cw._writers
    cw._writers = holder
    b = _bucket()
    b.unanswered = cw._Unanswered(["q1"], time.monotonic())
    cw._writers = operation
    body = {
        "name": b.name,
        "holder": operation.holder,
        "nonce": str(uuid.uuid4()),
        "pod_address": operation.pod_address,
    }
    # The listener answers the failure itself: an error that escaped it would raise here.
    transport = httpx.ASGITransport(app=_as_holder(holder))
    async with httpx.AsyncClient(transport=transport, base_url="http://writer") as client:
        answer = await client.post(
            writer_client.HAND_OVER_PATH, json=body, headers={"authorization": "Bearer s3cret"}
        )
    assert answer.status_code == 500
    assert holder.buckets == {} and b.stopping
    line = "could not hand a lease over: BackendUnavailableError: the shard cannot be read"
    assert line in caplog.text
    # The operation reads that answer as no token and waits the row out (`take_for_operation`).
    _through(monkeypatch, handler=lambda _r: httpx.Response(500, content=answer.content))
    lease = leases.RowLease(b.name, ttl_s=30, holder=operation.holder)
    assert await writer_client.ask_hand_over(HOLDER_ADDRESS, lease, operation.pod_address) is None


async def test_a_write_whose_bucket_was_handed_over_before_it_took_the_lock_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _rows(monkeypatch, leases.WriterRow("", uuid.uuid4(), None, -1.0))
    real_take = cw.take
    handed: list[str] = []
    started: list[str] = []

    async def hand_over_row(lease: leases.RowLease, *_a: Any) -> int:
        handed.append(lease.name)
        return 41

    async def start(b: cw.Bucket) -> None:
        started.append(b.name)

    async def taken_then_handed_over(org: str, namespace: str, bucket: int) -> cw.Bucket:
        b = await real_take(org, namespace, bucket)
        # A handover asked for once the take landed runs before the write that waited for
        # the take takes the bucket's lock.
        answer = await cw.hand_over(b.name, "operation", uuid.uuid4(), HOLDER_ADDRESS)
        assert answer is not None and answer[0] == 41
        return b

    monkeypatch.setattr(leases, "hand_over_writer_row", hand_over_row)
    monkeypatch.setattr(cw, "_start", start)
    monkeypatch.setattr(cw, "take", taken_then_handed_over)
    with pytest.raises(cw.WriterStarting):
        await cw.write("acme", "team", 0, [_write()])
    # The row went to a holder that waits for nothing: no epoch of this bucket may follow.
    assert handed == [cw.lease_name(7, NS_ID, 0)] and started == []


async def _directory(_org: str, _ns: str) -> Directory:
    return DIRECTORY


async def test_a_handover_of_a_bucket_inside_its_take_wait_passes_on_the_rest_of_it(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder's take still waits out a holder that stopped unheard, whose last insert
    can still land. The handover answers what is left of that wait, through the listener,
    and the operation waits it out, holding the lease, before it returns it: its close does
    not judge the unheard holder's last batch early."""
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    operation = cw._writers
    cw._writers = holder
    b = _bucket()
    b.started, b.starts_at = False, time.monotonic() + 0.3
    cw._writers = operation

    async def writer_row(_name: str) -> leases.WriterRow:
        return leases.WriterRow(b.lease.holder, b.lease.nonce, HOLDER_ADDRESS, 30.0)

    async def hand_over_row(lease: leases.RowLease, *_a: Any) -> int:
        lease.lost = True
        return 41

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    monkeypatch.setattr(cw.content_directory, "read_for_write", _directory)
    monkeypatch.setattr(leases, "writer_row", writer_row)
    monkeypatch.setattr(leases, "hand_over_writer_row", hand_over_row)
    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    holding = _signal_renewer(monkeypatch)
    _through(monkeypatch, _as_holder(holder))
    taking = asyncio.create_task(cw.take_for_operation("acme", "team", 0))
    await asyncio.wait_for(holding.wait(), 1)
    # Handed over, unstarted, so with no closing record: the operation holds the lease while
    # it waits, and forwarded writes answer writer_starting.
    assert not taking.done() and cw.operation_holds("acme", "team", 0)
    assert holder.buckets == {}
    lease = await taking
    assert lease.token == 41 and time.monotonic() >= b.starts_at
    assert _logs(fakes) == []


async def test_an_operation_asks_each_holder_the_row_names_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operation reads the row released, and a write's take wins it first. The next read
    names the write's holder, which the operation asks to hand the lease over rather than
    waiting for the row to expire; a holder that answers None is not asked again, nor is a
    row under the operation's own nonce, a handover whose answer was lost. The row released
    again is taken."""
    write = leases.WriterRow("h:2:w", uuid.uuid4(), HOLDER_ADDRESS, 30.0)
    reads = iter([RELEASED, write, write, None, RELEASED])
    taken = iter([False, True])
    asked: list[uuid.UUID] = []
    own_nonce: list[uuid.UUID] = []

    async def writer_row(_name: str) -> leases.WriterRow | None:
        found = next(reads)
        if found is not None:
            return found
        # None stands for the row under the operation's own nonce, learned when it asked.
        return leases.WriterRow(cw._writers.holder, own_nonce[0], "10.0.0.1:7001", 30.0)

    async def take_row(lease: leases.RowLease, _found: Any, _address: str) -> bool:
        if not next(taken):
            return False
        lease.token = 43
        lease.renewal_landed(time.monotonic())
        return True

    async def ask_hand_over(
        _address: str, lease: leases.RowLease, _own: str
    ) -> tuple[int, float] | None:
        own_nonce.append(lease.nonce)
        asked.append(write.nonce)
        return None

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float, *a: Any) -> None:
        await real_sleep(0 if delay == 1 else delay, *a)

    monkeypatch.setattr(cw.content_directory, "read_for_write", _directory)
    monkeypatch.setattr(leases, "writer_row", writer_row)
    monkeypatch.setattr(leases, "take_writer_row", take_row)
    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    lease = await cw.take_for_operation("acme", "team", 0)
    assert asked == [write.nonce] and lease.token == 43
    assert cw.operation_holds("acme", "team", 0)

    # A holder that hands the lease over: the operation takes its token and its wait.
    reads = iter([RELEASED, write])
    taken = iter([False])

    async def hands_over(_address: str, _lease: Any, _own: str) -> tuple[int, float] | None:
        asked.append(write.nonce)
        return 44, 0.0

    monkeypatch.setattr(writer_client, "ask_hand_over", hands_over)
    lease = await cw.take_for_operation("acme", "team", 1)
    assert asked == [write.nonce] * 2 and lease.token == 44


async def test_an_operations_take_of_a_row_that_goes_stale_as_its_tries_end_waits_a_take_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live holder that answers no handover keeps its row renewed until it stops just
    before the operation's tries end: the last try takes the stale row and waits a take's
    wait from there. So the take runs past `operation_take_bound_s`, up to
    `operation_wait_bound_s`, the bound a move abort's admission reads."""
    now = [1000.0]
    start = now[0]
    holder = leases.WriterRow("h:2:w", uuid.uuid4(), HOLDER_ADDRESS, 30.0)
    stopped = replace(holder, expires_in_s=-1.0)
    asked: list[uuid.UUID] = []

    async def writer_row(_name: str) -> leases.WriterRow:
        live = now[0] - start < cw.operation_take_bound_s() - 2
        return holder if live else stopped

    async def take_row(lease: leases.RowLease, found: Any, _address: str) -> bool:
        assert found is stopped
        lease.token = 45
        return True

    async def ask_hand_over(
        _address: str, _lease: leases.RowLease, _own: str
    ) -> tuple[int, float] | None:
        asked.append(holder.nonce)
        return None

    real_sleep = asyncio.sleep

    async def sleep(delay: float, *a: Any) -> None:
        now[0] += delay
        await real_sleep(0, *a)

    monkeypatch.setattr(cw.content_directory, "read_for_write", _directory)
    monkeypatch.setattr(leases, "writer_row", writer_row)
    monkeypatch.setattr(leases, "take_writer_row", take_row)
    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    monkeypatch.setattr(cw, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    # No renewal runs: its ticks would move the clock.
    monkeypatch.setattr(cw, "_start_renewer", lambda: None)
    lease = await cw.take_for_operation("acme", "team", 0)
    assert lease.token == 45 and asked == [holder.nonce]
    assert cw.operation_take_bound_s() < now[0] - start <= cw.operation_wait_bound_s()


async def test_a_bulk_write_starts_every_bucket_it_runs_before_it_writes_any(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = TWO
    uris = {
        content_directory.doc_bucket(doc_address(f"doc://{i}"), 2): f"doc://{i}" for i in range(16)
    }
    first = _bucket(two, 0)
    starting = _bucket(two, 1)
    starting.started, starting.starts_at = False, time.monotonic() + 60
    entries = [_write(uris[0]), _write(uris[1])]
    with pytest.raises(cw.WriterStarting):
        await cw.submit(two, entries)
    assert _tables(fakes) == [] and first.batch == 0
    # Once one bucket wrote, another's failure leaves the outcome unknown.
    starting.started, starting.starts_at = True, 0.0
    fakes.fail = "heads"
    with pytest.raises(cw.OutcomeUnknown):
        await cw.submit(two, entries)
    # A forwarded bucket answers only when its holder runs it: its writer_starting, once
    # the other bucket wrote, leaves the outcome unknown.
    cw._forget(starting)

    async def held_elsewhere(_org: str, _ns: str, bucket: int) -> cw.Bucket:
        raise cw.NotHolder(cw.lease_name(7, NS_ID, bucket), HOLDER_ADDRESS)

    monkeypatch.setattr(cw, "take", held_elsewhere)
    starting_answer = {"detail": {"reason": "writer_starting", "retry_after_s": 30}}
    _through(monkeypatch, handler=lambda _r: httpx.Response(503, json=starting_answer))
    fakes.calls.clear()
    with pytest.raises(cw.OutcomeUnknown):
        await cw.submit(two, entries)
    assert "heads" in _tables(fakes)


@pytest.mark.parametrize("released", [True, False])
async def test_a_forward_to_a_process_that_let_the_lease_go_reads_the_row_once_more(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, released: bool
) -> None:
    reads: list[int] = []
    sent: list[httpx.Request] = []

    async def take(_org: str, _ns: str, bucket: int) -> cw.Bucket:
        reads.append(bucket)
        if released and sent:
            return _bucket()  # the row read again is released: this process takes it
        raise cw.NotHolder(cw.lease_name(7, NS_ID, bucket), HOLDER_ADDRESS)

    def not_holder(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(409, json={"detail": {"code": writer_client.NOT_HOLDER}})

    monkeypatch.setattr(cw, "take", take)
    _through(monkeypatch, handler=not_holder)
    if released:
        assert await cw.submit(DIRECTORY, [_write()]) == [None]
        assert (len(reads), len(sent)) == (2, 1) and "heads" in _tables(fakes)
    else:
        # Answered so again, the write answers writer_starting, having written nothing.
        with pytest.raises(cw.WriterStarting):
            await cw.submit(DIRECTORY, [_write()])
        assert (len(reads), len(sent)) == (2, 2) and _tables(fakes) == []


async def test_no_listener_starts_without_a_port_and_one_binds_the_first_free_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_port", 0)
    assert await boot.start_content_writers(None) is None
    with writer_listener.bind(0, 1) as held:
        port = held.getsockname()[1]
        with pytest.raises(OSError):
            writer_listener.bind(port, 1)
        with writer_listener.bind(port, settings.content_writer_ports) as next_free:
            assert port < next_free.getsockname()[1] < port + settings.content_writer_ports


def test_a_holders_answer_is_raised_as_its_error() -> None:
    starting = writer_client.error(
        503, {"code": "BACKEND_UNAVAILABLE", "reason": "writer_starting", "retry_after_s": 7}
    )
    assert isinstance(starting, cw.WriterStarting) and starting.extra["retry_after_s"] == 7
    assert isinstance(writer_client.error(503, {"reason": "outcome_unknown"}), cw.OutcomeUnknown)
    assert isinstance(writer_client.error(500, {"code": "INTERNAL_ERROR"}), cw.OutcomeUnknown)
    assert isinstance(
        writer_client.error(409, {"code": "ERASURE_RUNNING", "message": "m"}),
        ErasureRunningError,
    )
    not_held = writer_client.error(409, {"code": "NOT_HOLDER"})
    assert isinstance(not_held, writer_client.NotHeld) and isinstance(not_held, cw.WriterStarting)
    moved = writer_client.error(503, {"reason": "namespace_moved", "retry_after_s": 1})
    assert isinstance(moved, writer_client.NamespaceMoved)
    assert moved.extra["reason"] == "namespace_moved" and moved.extra["retry_after_s"] == 1
    # A namespace the holder found being restored keeps its class, so an erasure step the
    # forward refused counts no saga attempt, as when the refusal is raised locally.
    restoring = writer_client.error(503, NamespaceRestoring().to_detail())
    assert isinstance(restoring, NamespaceRestoring) and restoring.extra["retry_after_s"] == 30
    step = saga_steps.ErasureStepError("content_shards.erase_by_user", restoring)
    assert saga._gives_back_attempt(step)
    # A body the holder could not read wrote nothing, and the same body fails again.
    unread = writer_client.error(400, {"code": "BAD_REQUEST", "message": "malformed: KeyError"})
    assert not isinstance(unread, BackendUnavailableError)
    assert (unread.status_code, unread.code, unread.message) == (
        500,
        "INTERNAL_ERROR",
        "malformed: KeyError",
    )
    assert "retry_after_s" not in unread.extra and unread.headers() is None


# -- returned vectors ------------------------------------------------------------------------

# A content model of three dimensions, the width of `_vector`'s values, and the namespace
# under it, with one writer bucket and with two.
MODEL = "prefix:3:m"
VECTORS = Directory(**{**DIRECTORY.__dict__, "models": (MODEL,)})
VECTORS_TWO = Directory(**{**TWO.__dict__, "models": (MODEL,)})


def _vector(version: int, *, uri: str = URI, model: str = MODEL, chunk: int = 0) -> cb.Embedded:
    return cb.Embedded(
        doc_key=doc_address(uri),
        content_version=version,
        chunk=chunk,
        model=model,
        values=(1, -2, 127),
        scale=0.5,
        input_hmac=b"\x07" * 32,
        hidden=True,
        hidden_passage=9,
    )


def _two_buckets() -> list[str]:
    """Two documents of a namespace of two buckets: one of bucket 0, then one of bucket 1."""
    uris = [f"doc://{i}" for i in range(64)]
    return [
        next(u for u in uris if content_directory.doc_bucket(doc_address(u), 2) == bucket)
        for bucket in (0, 1)
    ]


def test_a_vector_lands_only_while_its_versions_head_is_live_and_its_batch_ends_it_not() -> None:
    heads = [
        _head(100, cb.head_version(1, 2)),
        _head(90, cb.head_version(1, 2), "superseded"),
        _head(5, cb.head_version(1, 1), "erased", uri="doc://b"),
    ]
    vectors = [_vector(100), _vector(90), _vector(5, uri="doc://b"), _vector(1, uri="doc://c")]
    assert cb.landing(vectors, heads, [MODEL]) == [True, False, False, False]
    ending = [{"doc_key": KEY, "content_version": 100, "state": "superseded"}]
    assert cb.landing(vectors, heads, [MODEL], ending) == [False, False, False, False]
    assert cb.landing(vectors, heads, [MODEL], [{**ending[0], "state": "live"}])[0]
    # A model a switch retired is no longer the namespace's: its vector is dropped.
    retired = _vector(100, model="prefix:3:old")
    assert cb.landing([retired, _vector(100)], heads, [MODEL]) == [False, True]


def test_a_returned_vector_keeps_every_value_on_the_wire() -> None:
    v = _vector(100)
    assert cb.vector_from_wire(cb.vector_to_wire(v)) == v


def test_a_vector_its_model_cannot_hold_is_refused_where_it_is_made() -> None:
    good = cb.vector_to_wire(_vector(100))
    bad: list[dict[str, Any]] = [
        {"values": (1, -2, 128)},  # past int8
        {"values": (1, -129, 0)},
        {"values": (1, 2)},  # not the model's width
        {"model": "m"},  # an endpoint's model, of 1,024 dimensions
        {"scale": float("nan")},
        {"scale": -0.5},
    ]
    for change in bad:
        with pytest.raises(ValueError):
            cb.Embedded(**{**_vector(100).__dict__, **change})
    # The wire's codec makes one the same way.
    with pytest.raises(ValueError):
        cb.vector_from_wire({"d": {**good["d"], "values": [1, 2, 300]}})
    edge = cb.Embedded(**{**_vector(100).__dict__, "values": (-128, 0, 127), "scale": 0.0})
    assert edge.values == (-128, 0, 127)


async def test_returned_vectors_land_before_the_heads_with_their_version_in_the_log(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    timed: list[float] = []
    monkeypatch.setattr(metrics, "record_content_vector_lag", timed.append)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    results, landed = await cw._batch(b, [_write("doc://b")], [_vector(100), _vector(90)])
    assert results == [None] and landed == [True, False]
    order = _tables(fakes)
    assert order.index("vectors") < order.index("heads")
    [row] = _inserted(fakes)["vectors"]
    assert (row["doc_key"], row["content_version"], row["model"]) == (KEY, 100, MODEL)
    assert (row["vector"], row["scale"], row["hidden"], row["hidden_passage"]) == (
        [1, -2, 127],
        0.5,
        1,
        9,
    )
    assert row["input_hmac"] == b"\x07" * 32
    assert "ins_time" not in row and (row["org_id"], row["ns_id"]) == (7, NS_ID)
    [log] = _logs(fakes)
    logged = cb.rows_of(log.payload)["vectors"]
    assert [(r["doc_key"], r["content_version"]) for r in logged] == [(KEY, 100)]
    assert len(timed) == 1


async def test_a_landed_vector_takes_one_back_from_its_models_count_and_a_dropped_one_none(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    _, landed = await cw._batch(_bucket(VECTORS), [], [_vector(100), _vector(90)])
    assert landed == [True, False]
    [row] = _inserted(fakes)["metering"]
    assert (row["metric"], row["value"], row["org"], row["namespace"]) == (
        unembedded_metric(MODEL),
        -1,
        "acme",
        "team",
    )


def test_an_endpoint_models_vector_holds_the_content_width() -> None:
    wide = (1,) * CONTENT_DIMS
    v = cb.Embedded(**{**_vector(100).__dict__, "model": "endpoint-model", "values": wide})
    assert len(v.values) == CONTENT_DIMS
    with pytest.raises(ValueError):
        cb.Embedded(**{**_vector(100).__dict__, "model": "endpoint-model"})


def test_an_entrys_upstream_change_time_crosses_the_wire_and_names_its_zone() -> None:
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert cb.entry_from_wire(cb.entry_to_wire(_write(changed_at=at))).changed_at == at
    assert cb.entry_from_wire(cb.entry_to_wire(_write())).changed_at is None
    with pytest.raises(ValueError):
        _write(changed_at=datetime(2026, 1, 2))


async def test_a_vector_of_a_version_its_own_batch_erases_is_dropped(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    results, landed = await cw._batch(b, [erase], [_vector(100)])
    assert results == [None] and landed == [False]
    assert "vectors" not in _tables(fakes)
    assert [h["state"] for h in _inserted(fakes)["heads"]] == ["erased"]


async def test_a_batch_of_vectors_alone_writes_no_head_and_rechecks_its_lease(
    fakes: _Fakes,
) -> None:
    b = _bucket(VECTORS)
    # No live head: nothing is written, not even a log.
    assert await cw._batch(b, [], [_vector(100)]) == ([], [False])
    assert _tables(fakes) == [] and b.batch == 0
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.renewed = False
    with pytest.raises(cw.OutcomeUnknown):
        await cw._batch(b, [], [_vector(100)])
    # Its code row, its version's group interned again with its bitmap row, and its count.
    assert _tables(fakes) == [
        "log",
        "vectors",
        "vector_codes",
        "access_groups",
        "access_principal_groups",
        "metering",
    ]
    assert [n for n, _ in fakes.calls][-1] == "recheck"


async def test_a_take_counts_a_last_batch_of_vectors_alone_as_landed(fakes: _Fakes) -> None:
    """Its vectors were of live versions: there is no head to withdraw."""
    b = _bucket(VECTORS)
    last = batch_logs.Log(
        7,
        NS_ID,
        "acme",
        0,
        cb.head_version(1, 4),
        batch_logs.BATCH,
        True,
        cb.payload({"vectors": [{"doc_key": KEY, "content_version": 100}]}),
        datetime.now(UTC),
    )
    await cw.close_batch(b, "shard", last, 1)  # type: ignore[arg-type]
    [closing] = _logs(fakes)
    assert (closing.kind, closing.head_version, closing.prev_landed) == (
        "closing",
        cb.head_version(1, 4),
        True,
    )
    assert "versions_held" not in [n for n, _ in fakes.calls]


async def test_returned_vectors_ride_the_buckets_next_batch_with_its_queued_writes(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    queued = cw.write("acme", "team", 0, [_write("doc://b")], sync=False)
    returned = cw.take_vectors("acme", "team", 0, [_vector(100), _vector(1)])
    assert await asyncio.gather(queued, returned) == [[None], [True, False]]
    assert len(_logs(fakes)) == 1 and b.batch == 1
    assert not b.vectors and not b.queue


async def test_a_caller_that_gives_up_leaves_its_batchs_other_callers_their_answers(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    write = cw.write("acme", "team", 0, [_write("doc://b")], sync=False)
    gone = [
        asyncio.create_task(write),
        asyncio.create_task(cw.take_vectors("acme", "team", 0, [_vector(100)])),
    ]
    returned = asyncio.create_task(cw.take_vectors("acme", "team", 0, [_vector(100, chunk=1)]))
    await asyncio.sleep(0.01)
    for task in gone:
        task.cancel()  # an op timeout: its futures are done before the batch answers
    assert await asyncio.wait_for(returned, 1) == [True]
    assert b.flusher is not None and b.flusher.exception() is None
    # What the callers that gave up sent was in the batch: it landed all the same.
    assert len(_inserted(fakes)["heads"]) == 1 and b.batch == 1
    assert sorted(r["chunk"] for r in _inserted(fakes)["vectors"]) == [0, 1]


async def test_vectors_queued_while_the_batch_runs_land_in_the_next_with_no_later_change(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    running, go_on = asyncio.Event(), asyncio.Event()
    batch = cw._batch

    async def held(*args: Any) -> Any:
        running.set()
        await go_on.wait()
        return await batch(*args)

    monkeypatch.setattr(cw, "_batch", held)
    first = asyncio.create_task(cw.take_vectors("acme", "team", 0, [_vector(100)]))
    await running.wait()
    # Queued once the batch took the queue, as `submit_vectors` queues a step after its
    # bucket's lock was let go, and no change after it.
    later = asyncio.create_task(cw._vectors_on(b, [_vector(100, chunk=1)]))
    await asyncio.sleep(0)
    go_on.set()

    assert await asyncio.wait_for(asyncio.gather(first, later), 5) == [[True], [True]]
    assert b.batch == 2 and len(_logs(fakes)) == 2 and not b.vectors
    inserted = [r["chunk"] for n, rows in fakes.calls if n == "vectors" for r in rows]
    assert inserted == [0, 1]


async def test_vectors_queued_while_a_batch_fails_land_in_the_next(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    b = _bucket(VECTORS)
    running, go_on = asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    async def failing_first(bucket: cw.Bucket, entries: Any, vectors: list[Any]) -> Any:
        calls.append(len(vectors))
        if len(calls) > 1:
            return [], [True] * len(vectors)
        running.set()
        await go_on.wait()
        raise RuntimeError("batch log not written")

    monkeypatch.setattr(cw, "_batch", failing_first)
    first = asyncio.create_task(cw.take_vectors("acme", "team", 0, [_vector(100)]))
    await running.wait()
    later = asyncio.create_task(cw._vectors_on(b, [_vector(100, chunk=1)]))
    await asyncio.sleep(0)
    go_on.set()

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(first, 5)
    assert await asyncio.wait_for(later, 5) == [True]
    assert calls == [1, 1] and not b.vectors


async def test_a_change_to_a_document_of_another_bucket_is_refused(fakes: _Fakes) -> None:
    b = _bucket(VECTORS_TWO, 0)
    own, other = _two_buckets()
    for call in (
        cw.write("acme", "team", 0, [_write(other)]),
        cw.take_vectors("acme", "team", 0, [_vector(1, uri=other)]),
    ):
        with pytest.raises(writer_client.NamespaceMoved) as e:
            await call
        assert e.value.extra["reason"] == "namespace_moved"
    assert _tables(fakes) == [] and b.batch == 0
    assert await cw.write("acme", "team", 0, [_write(own)]) == [None]


async def test_a_take_refuses_a_bucket_past_the_count_before_it_takes_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sender that read two buckets before a change to one names bucket 1: had the take
    held it, a later change back to two would leave bucket 1 refusing every write."""
    sent = _rows(monkeypatch, leases.WriterRow("", uuid.uuid4(), None, -1.0))
    for call in (
        cw.write("acme", "team", 1, [_write()]),
        cw.take_vectors("acme", "team", 1, [_vector(1)]),
    ):
        with pytest.raises(writer_client.NamespaceMoved) as e:
            await call
        assert e.value.extra["retry_after_s"] == 1
    assert sent == [] and cw._writers.buckets == {}


@pytest.mark.parametrize("released", [True, False])
@pytest.mark.parametrize(
    "second_read",
    [DIRECTORY, ErasureRunningError("dropping"), ConnectionResetError()],
    ids=["count_changed", "drop_started", "failover"],
)
async def test_a_take_whose_read_while_holding_the_row_refuses_or_fails_lets_it_go(
    monkeypatch: pytest.MonkeyPatch, released: bool, second_read: Directory | Exception
) -> None:
    """Once a take holds the row it reads the directory again. That read finds another count
    when a change from two buckets to one committed and handed bucket 1's row back since the
    take's first read, or it fails, as a drop that started or a Postgres failover leaves it.
    The take lets the row go, then refuses or raises the read's error, so no holder keeps
    bucket 1 under the old count. A row taken from a holder that stopped unheard is left to
    expire, keeping the next take's wait."""
    found = (
        leases.WriterRow("", uuid.uuid4(), None, -1.0)
        if released
        else leases.WriterRow("h:1:x", uuid.uuid4(), "10.0.0.9:7001", -1.0)
    )
    sent = _rows(monkeypatch, found)
    reads = iter([TWO, second_read])

    async def read_for_write(_org: str, _ns: str) -> Directory:
        read = next(reads)
        if isinstance(read, Exception):
            raise read
        return read

    async def release(lease: leases.RowLease) -> bool:
        sent.append(f"release:{lease.name}")
        return True

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(leases, "release_writer_row", release)
    refused = isinstance(second_read, Directory)
    with pytest.raises(writer_client.NamespaceMoved if refused else type(second_read)) as e:
        await cw.take("acme", "team", 1)
    if refused:
        assert e.value.extra["reason"] == "namespace_moved"
    else:
        assert e.value is second_read
    let_go = [f"release:{cw.lease_name(7, NS_ID, 1)}"] if released else []
    assert sent == ["state", "take:10.0.0.1:7001", *let_go]
    assert cw._writers.buckets == {}


async def test_a_take_keeps_the_directory_row_it_read_while_holding_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _rows(monkeypatch, leases.WriterRow("", uuid.uuid4(), None, -1.0))
    newer = Directory(**{**TWO.__dict__, "models": ("m", "n")})
    reads = iter([TWO, newer])

    async def read_for_write(_org: str, _ns: str) -> Directory:
        return next(reads)

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    b = await cw.take("acme", "team", 1)
    assert b.entry is newer and cw._writers.buckets[b.key] is b


RELEASED = leases.WriterRow("", uuid.uuid4(), None, -1.0)
# Expired under a holder that stopped unheard.
UNHEARD = leases.WriterRow("h:1:x", uuid.uuid4(), "10.0.0.9:7001", -1.0)


@pytest.mark.parametrize("found", [None, RELEASED, UNHEARD], ids=["missing", "released", "unheard"])
async def test_a_take_whose_answer_was_lost_releases_a_row_nothing_ran_under(
    monkeypatch: pytest.MonkeyPatch, found: leases.WriterRow | None
) -> None:
    """The take's statement committed and its answer was lost, as a connection reset in a
    Postgres failover leaves it. A row that was missing or released, under which nothing
    ran, is released by the lease's nonce, so its next take waits for nothing; one taken
    from a holder that stopped unheard is left to expire, keeping that wait. `take` and
    `take_for_operation` raise the take's error either way."""
    _rows(monkeypatch, found)
    taken: dict[str, uuid.UUID] = {}
    released: list[uuid.UUID] = []

    async def take_row(lease: leases.RowLease, _found: Any, _address: str) -> bool:
        taken[lease.name] = lease.nonce
        raise ConnectionResetError

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.nonce)
        return taken.get(lease.name) == lease.nonce

    monkeypatch.setattr(leases, "take_writer_row", take_row)
    monkeypatch.setattr(leases, "release_writer_row", release_row)
    name = cw.lease_name(7, NS_ID, 0)
    for take in (cw.take, cw.take_for_operation):
        taken.clear()
        released.clear()
        with pytest.raises(ConnectionResetError):
            await take("acme", "team", 0)
        assert released == ([] if found is UNHEARD else [taken[name]])
    assert cw._writers.buckets == {} and cw._writers.operations == {}


# A live holder's row, which hands the lease over with a minute of its take wait left.
HANDED = leases.WriterRow("h:2:w", uuid.uuid4(), HOLDER_ADDRESS, 30.0)


@pytest.mark.parametrize(
    "found",
    [None, RELEASED, UNHEARD, HANDED],
    ids=["missing", "released", "unheard", "handed-over"],
)
async def test_an_operation_cancelled_inside_its_take_wait_lets_its_row_go(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers, found: leases.WriterRow | None
) -> None:
    """An operation cancelled while it waits out its take stops renewing the lease and lets
    the row go as a failed take does. A row that was missing or released, under which
    nothing ran, is released by the lease's nonce; one taken from a holder that stopped
    unheard, or handed over with its wait left, expires, keeping that wait."""
    # Under local durability a released row's take waits too: a minute, renewed every 10 ms.
    monkeypatch.setattr(settings, "pg_durability", "local")
    monkeypatch.setattr(cw, "_ttl", lambda: 0.06)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 60.0)
    _rows(monkeypatch, found)
    released: list[uuid.UUID] = []

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.nonce)
        return True

    async def ask_hand_over(_address: str, _lease: Any, _own: str) -> tuple[int, float]:
        return 41, 60.0

    monkeypatch.setattr(leases, "release_writer_row", release_row)
    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    holding = _signal_renewer(monkeypatch)
    taking = asyncio.create_task(cw.take_for_operation("acme", "team", 0))
    await asyncio.wait_for(holding.wait(), 1)
    lease = writers.operations[("acme", "team", 0)]
    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking
    assert writers.operations == {} and not cw.operation_holds("acme", "team", 0)
    assert released == ([lease.nonce] if found in (None, RELEASED) else [])
    # The renewer ends once nothing is held.
    assert writers.renewer is not None
    await asyncio.wait_for(writers.renewer, 1)


@pytest.mark.parametrize(
    "found",
    [None, RELEASED, UNHEARD, HANDED],
    ids=["missing", "released", "unheard", "handed-over"],
)
async def test_an_operation_that_waited_out_every_writer_waits_for_none_of_its_take(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers, found: leases.WriterRow | None
) -> None:
    """An org deletion past its stop wait takes each lease at once (`waited`). Fails when
    it still waits the take's wait, a minute here and, by default, the TTL plus the send
    bound for each namespace, which holds the deletion pass past its deadline."""
    monkeypatch.setattr(settings, "pg_durability", "local")
    monkeypatch.setattr(cw, "_ttl", lambda: 0.06)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 60.0)
    _rows(monkeypatch, found)

    async def ask_hand_over(_address: str, _lease: Any, _own: str) -> tuple[int, float]:
        return 41, 60.0

    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    taking = cw.take_for_operation("acme", "team", 0, waited=True)
    lease = await asyncio.wait_for(taking, 1)
    assert writers.operations[("acme", "team", 0)] is lease
    released: list[str] = []

    async def release_row(held: leases.RowLease) -> bool:
        released.append(held.name)
        return True

    monkeypatch.setattr(leases, "release_writer_row", release_row)
    await cw.hand_back("acme", "team", [0])
    assert released == [lease.name] and writers.operations == {}
    assert writers.renewer is not None
    await asyncio.wait_for(writers.renewer, 1)


async def test_an_operation_cancelled_again_while_it_lets_its_row_go_stops_its_renewal(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers
) -> None:
    """The lease leaves `operations` before its row is let go: an operation cancelled again
    inside that release, by a shutdown after a deadline, still leaves the lease unrenewed."""
    monkeypatch.setattr(cw, "_ttl", lambda: 0.06)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 60.0)
    _rows(monkeypatch, None)
    releasing = asyncio.Event()

    async def release_row(_lease: leases.RowLease) -> bool:
        releasing.set()
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(leases, "release_writer_row", release_row)
    holding = _signal_renewer(monkeypatch)
    taking = asyncio.create_task(cw.take_for_operation("acme", "team", 0))
    await asyncio.wait_for(holding.wait(), 1)
    taking.cancel()
    await asyncio.wait_for(releasing.wait(), 1)
    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking
    assert writers.operations == {} and not cw.operation_holds("acme", "team", 0)
    assert writers.renewer is not None
    await asyncio.wait_for(writers.renewer, 1)


async def test_an_operation_cancelled_among_its_hand_backs_renews_none_of_its_leases(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers
) -> None:
    """Fails when an operation cancelled inside its first hand-back, by a cut at its
    deadline, keeps the other buckets' leases in `operations`: they stay renewed while the
    process lives, and its next operation of the namespace finds them held."""

    async def take_for_operation(
        org: str, ns: str, bucket: int, *, entry: Any = None, waited: bool = False
    ) -> leases.RowLease:
        lease = leases.RowLease(f"w:{bucket}", ttl_s=60, holder=writers.holder)
        writers.operations[(org, ns, bucket)] = lease
        return lease

    releasing = asyncio.Event()

    async def release_row(_lease: leases.RowLease) -> bool:
        releasing.set()
        await asyncio.Event().wait()
        return True

    async def operate() -> None:
        async with cw.operation_leases("acme", "team", range(4)):
            pass

    monkeypatch.setattr(cw, "take_for_operation", take_for_operation)
    monkeypatch.setattr(leases, "release_writer_row", release_row)
    running = asyncio.create_task(operate())
    await asyncio.wait_for(releasing.wait(), 1)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert writers.operations == {}


async def test_a_hand_back_whose_release_fails_logs_it_and_releases_the_other_leases(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when one failed release stops the hand-back: every later bucket's row is left
    to expire, and the next take of it waits a TTL and the send bound instead of nothing."""

    async def take_for_operation(
        org: str, ns: str, bucket: int, *, entry: Any = None, waited: bool = False
    ) -> leases.RowLease:
        lease = leases.RowLease(f"w:{bucket}", ttl_s=60, holder=writers.holder)
        writers.operations[(org, ns, bucket)] = lease
        return lease

    released: list[str] = []

    async def release_row(lease: leases.RowLease) -> bool:
        if lease.name == "w:0":
            raise ConnectionResetError("reset by peer")
        released.append(lease.name)
        return True

    monkeypatch.setattr(cw, "take_for_operation", take_for_operation)
    monkeypatch.setattr(leases, "release_writer_row", release_row)
    async with cw.operation_leases("acme", "team", range(3)):
        pass
    assert sorted(released) == ["w:1", "w:2"] and writers.operations == {}
    line = "content writer w:0: hand-back failed: ConnectionResetError: reset by peer"
    assert line in caplog.text


async def test_a_release_after_a_lost_take_answer_that_fails_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _rows(monkeypatch, None)

    async def take_row(*_a: Any) -> bool:
        raise ConnectionResetError("reset")

    async def release_row(_lease: leases.RowLease) -> bool:
        raise TimeoutError

    monkeypatch.setattr(leases, "take_writer_row", take_row)
    monkeypatch.setattr(leases, "release_writer_row", release_row)
    with pytest.raises(ConnectionResetError, match="reset"):
        await cw.take("acme", "team", 0)
    line = f"content writer {cw.lease_name(7, NS_ID, 0)}: release of an unfinished take failed"
    assert f"{line}: TimeoutError" in caplog.text


async def test_a_handover_asked_while_the_take_runs_waits_for_its_bucket(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A take commits a released row, which owes no wait under synchronous durability, then
    reads the directory again before it makes the bucket. A handover request that arrives
    between the two waits for the take, then hands over the bucket it made, and the write
    that started the take finds it let go: it answers writer_starting, having started no
    epoch under the lease it lost. A take that fails meanwhile, or still runs after half the
    TTL, answers None."""
    _rows(monkeypatch, RELEASED)
    name = cw.lease_name(7, NS_ID, 0)
    reads = 0
    holding = asyncio.Event()
    second: asyncio.Future[Directory] = asyncio.get_running_loop().create_future()
    moved: list[str] = []
    released: list[str] = []
    writes: list[asyncio.Task[list[Refusal | None]]] = []

    async def read_for_write(_org: str, _ns: str) -> Directory:
        nonlocal reads
        reads += 1
        if reads % 2:
            return DIRECTORY
        # Each take's second read, while it holds the row, waits for the test.
        holding.set()
        return await second

    async def hand_over_row(lease: leases.RowLease, to: str, _n: uuid.UUID, _a: str) -> int:
        moved.append(to)
        lease.lost = True
        return 41

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.name)
        return True

    async def asked_while_taking() -> asyncio.Task[tuple[int, float] | None]:
        nonlocal second
        second = asyncio.get_running_loop().create_future()
        holding.clear()
        write = asyncio.create_task(cw.write("acme", "team", 0, [_write()]))
        await asyncio.wait_for(holding.wait(), 1)
        asked = asyncio.create_task(cw.hand_over(name, "op:1:x", uuid.uuid4(), "10.0.0.3:7001"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not asked.done() and not write.done()
        writes.append(write)
        return asked

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(leases, "hand_over_writer_row", hand_over_row)
    monkeypatch.setattr(leases, "release_writer_row", release_row)

    asked = await asked_while_taking()
    second.set_result(DIRECTORY)
    assert await asked == (41, 0.0) and moved == ["op:1:x"]
    with pytest.raises(cw.WriterStarting):
        await writes[-1]
    assert _tables(fakes) == [] and cw._writers.buckets == {}
    assert cw._writers.taking_names == {}

    asked = await asked_while_taking()
    second.set_exception(ConnectionResetError())
    assert await asked is None
    with pytest.raises(ConnectionResetError):
        await writes[-1]
    assert released == [name]

    monkeypatch.setattr(cw, "_ttl", lambda: 0.02)
    asked = await asked_while_taking()
    assert await asyncio.wait_for(asked, 1) is None and not writes[-1].done()
    second.set_exception(ConnectionResetError())
    with pytest.raises(ConnectionResetError):
        await writes[-1]
    assert moved == ["op:1:x"] and cw._writers.taking_names == {}


async def test_a_bucket_let_go_before_it_started_is_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that waited for a take can find the bucket handed over by then, by a
    handover request that waited for the same take, or its lease lost: it answers
    writer_starting and starts no epoch under a lease that is no longer its."""
    started: list[str] = []

    async def start(b: cw.Bucket) -> None:
        started.append(b.name)

    monkeypatch.setattr(cw, "_start", start)
    b = _bucket()
    b.started = False
    b.stopping = True
    with pytest.raises(cw.WriterStarting):
        await cw.ready(b, 5)
    b.stopping, b.lease.lost = False, True
    with pytest.raises(cw.WriterStarting):
        await cw.ready(b, 5)
    assert started == []
    b.lease.lost = False
    await cw.ready(b, 5)
    assert started == [b.name]


def _starts(monkeypatch: pytest.MonkeyPatch, fakes: _Fakes) -> dict[str, Exception]:
    """Fakes of what a bucket's start reads and writes beside the batch's: the shard's
    epochs, as its `writer_epochs` inserts left them, the placement row, the holds and the
    largest group index. The last holder left its batch 3 of epoch 1 unclosed, and it did
    not land. The errors to raise once, by step: `epochs`, `holds`, `largest`, or the table
    whose insert fails (`writer_epochs`, `heads`)."""
    failing: dict[str, Exception] = {}

    def fail(step: str) -> None:
        if step in failing:
            raise failing.pop(step)

    async def epochs(*_a: Any) -> shard_writes.Epochs:
        fail("epochs")
        inserted = [r["epoch"] for n, rows in fakes.calls if n == "writer_epochs" for r in rows]
        top = max([1, *inserted])
        return shard_writes.Epochs(own=top, top=top)

    insert = shard_writes.insert

    async def insert_or_fail(c: Any, table: str, rows: Any, token: str = "") -> None:
        fail(table)
        await insert(c, table, rows, token)

    async def placed(*_a: Any) -> None:
        return None

    async def owners(_org: str, _namespaces: Any) -> dict[str, str]:
        fail("holds")
        return {}

    async def largest(*_a: Any) -> int | None:
        fail("largest")
        return None

    monkeypatch.setattr(shard_writes, "epochs", epochs)
    monkeypatch.setattr(shard_writes, "insert", insert_or_fail)
    monkeypatch.setattr(content_placement, "insert", placed)
    monkeypatch.setattr(cw, "hold_owners", owners)
    monkeypatch.setattr(cw.group_store, "largest_index", largest)
    at = cb.head_version(1, 3)
    payload = cb.payload({"heads": [{**_head_row(200, "live"), "head_version": at}]})
    fakes.newest = batch_logs.Log(
        7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC)
    )
    return failing


def _fail_once(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, error: Exception) -> None:
    """`owner.name` raises `error` at its next call, then runs as before."""
    real = getattr(owner, name)

    async def failing(*_a: Any, **_k: Any) -> Any:
        monkeypatch.setattr(owner, name, real)
        raise error

    monkeypatch.setattr(owner, name, failing)


# The errors the stores raise: the ClickHouse client's own for a statement past its
# deadline, a send started too late or a connection lost past its retry, a Postgres
# outage as the driver raises it, and a state of ClickHouse's own that clears.
@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("epochs", BackendTimeoutError("the read ran past its 30 s deadline")),
        ("writer_epochs", ch.LateSendError("the insert started past its deadline")),
        ("heads", BackendUnavailableError("the shard's connection was reset")),
        ("holds", asyncpg.exceptions.TooManyConnectionsError("too many clients already")),
        ("largest", DatabaseError("Code: 252. DB::Exception: Too many parts (3000)")),
    ],
    ids=["epoch read", "epoch insert", "withdrawn heads", "holds", "largest index"],
)
async def test_a_start_that_fails_answers_writer_starting_and_the_next_write_starts_it(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    error: Exception,
) -> None:
    """A failure while the bucket starts, in its epoch read or insert, in the withdrawn
    heads that close the last holder's batch, or in the holds or largest index read,
    answers writer_starting: none of the write was sent. The next write starts the bucket
    again, and closes the epoch a failed start left with no row."""
    _starts(monkeypatch, fakes)[step] = error
    b = _bucket()
    b.started = False
    with pytest.raises(cw.WriterStarting) as e:
        await cw.write("acme", "team", 0, [_write()])
    assert type(e.value) is cw.WriterStarting and e.value.extra["retry_after_s"] == 1
    assert e.value.__cause__ is error and not b.started
    line = f"content writer {b.name}: start failed: {type(error).__name__}: {error}"
    assert line in [r.getMessage() for r in caplog.records]
    assert "segments" not in _tables(fakes)
    # The next start reads the closing record of the last holder's batch, if one landed.
    fakes.newest = (_logs(fakes) or [fakes.newest])[-1]
    assert await cw.write("acme", "team", 0, [_write()]) == [None]
    assert b.started and "segments" in _tables(fakes)
    # The last holder's batch 3 of epoch 1 is closed once. A start that failed after its
    # epoch 2 was in left that epoch with no row, so the next start closes it at batch 0.
    closed = [cb.head_version(1, 3)]
    if step in ("heads", "holds", "largest"):
        closed.append(cb.head_version(2, 0))
    logs = _logs(fakes)
    assert [log.kind for log in logs] == ["closing"] * len(closed) + ["batch"]
    assert [log.head_version for log in logs[:-1]] == closed


@pytest.mark.parametrize(
    ("owner", "name", "error", "wait"),
    [
        (shard_writes, "heads_of", BackendTimeoutError("the read ran past its deadline"), 1),
        (source_keys, "batch_keys", pg.PostgresUnavailableError("Postgres did not answer"), 1),
        # ClickHouse short of memory asks for 5 s, which the answer keeps.
        (shard_writes, "heads_of", OverloadedError("short of memory", retry_after_s=5), 5),
        (content_directory, "resolve", OverloadedError("the Postgres pool stayed busy"), 1),
    ],
    ids=["heads read", "keys", "short of memory", "directory refresh"],
)
async def test_a_batch_that_fails_before_its_log_answers_writer_starting_and_sends_nothing(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    owner: Any,
    name: str,
    error: Exception,
    wait: int,
) -> None:
    """A store that fails a step before the batch's log, its heads read, its keys and
    holds statement or its directory refresh, answers writer_starting with the store's
    wait, at least 1 s: none of the batch was sent. The next batch runs, at the same batch
    number."""
    b = _bucket()
    _fail_once(monkeypatch, owner, name, error)
    with pytest.raises(cw.WriterStarting) as e:
        await cw.run(b, [_write()])
    assert type(e.value) is cw.WriterStarting and e.value.extra["retry_after_s"] == wait
    assert e.value.__cause__ is error and _tables(fakes) == []
    line = f"content writer {b.name}: batch failed: {type(error).__name__}: {error}"
    assert line in [r.getMessage() for r in caplog.records]
    assert await cw.run(b, [_write()]) == [None]
    assert [log.kind for log in _logs(fakes)] == ["batch"] and b.batch == 1


def _no_index_left(monkeypatch: pytest.MonkeyPatch, _f: _Fakes, _b: cw.Bucket) -> list[Entry]:
    def exhausted(*_a: Any, **_k: Any) -> Any:
        raise IndexesExhausted("the batch's new groups pass the bucket's indexes")

    monkeypatch.setattr(cw, "intern", exhausted)
    return [_write()]


def _key_does_not_open(_m: pytest.MonkeyPatch, fakes: _Fakes, _b: cw.Bucket) -> list[Entry]:
    fakes.heads = [_head(100, cb.head_version(1, 1), wrapped_key=b"corrupt")]
    read = Read(100, cb.head_version(1, 1))
    return [Entry(URI, Op.METADATA, over=read, content_version=100, sealed={"d": "x"})]


def _bug_in_the_start(monkeypatch: pytest.MonkeyPatch, fakes: _Fakes, b: cw.Bucket) -> list[Entry]:
    _starts(monkeypatch, fakes)["largest"] = KeyError("largest")
    b.started = False
    return [_write()]


def _no_directory_row(monkeypatch: pytest.MonkeyPatch, _f: _Fakes, _b: cw.Bucket) -> list[Entry]:
    async def unplaced(*_a: Any) -> Any:
        raise content_directory.NamespaceNotPlaced("a content namespace has no directory row")

    monkeypatch.setattr(content_directory, "resolve", unplaced)
    return [_write()]


def _no_model(_m: pytest.MonkeyPatch, _f: _Fakes, b: cw.Bucket) -> list[Entry]:
    b.entry = Directory(**{**DIRECTORY.__dict__, "models": ()})
    return [_write()]


# A failure before the batch's log that is neither a store failure nor one of the writer's
# own answers, which a retry would meet again: new groups past the bucket's indexes, a
# stored key that does not open, a missing directory row or model, or another bug.
_NOT_A_STORE = pytest.mark.parametrize(
    ("cause", "error"),
    [
        (_no_index_left, IndexesExhausted),
        (_key_does_not_open, SealBroken),
        (_bug_in_the_start, KeyError),
        (_no_directory_row, content_directory.NamespaceNotPlaced),
        (_no_model, content_directory.NamespaceNotPlaced),
    ],
    ids=["indexes exhausted", "key does not open", "bug in the start", "no row", "no model"],
)


@_NOT_A_STORE
async def test_a_failure_no_store_caused_raises_as_it_is_and_sends_no_batch(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cause: Callable[[pytest.MonkeyPatch, _Fakes, cw.Bucket], list[Entry]],
    error: type[Exception],
) -> None:
    """A failure before the batch's log that a retry would meet again, a refusal or a
    bug, raises as it is, never writer_starting, so its sender does not retry it every
    second and the transport logs its traceback. None of the batch was sent."""
    b = _bucket()
    entries = cause(monkeypatch, fakes, b)
    with pytest.raises(error) as e:
        await cw.write("acme", "team", 0, entries)
    assert type(e.value) is error
    assert "batch" not in [log.kind for log in _logs(fakes)] and "segments" not in _tables(fakes)
    assert " failed: " not in caplog.text and b.batch == 0


@pytest.mark.parametrize("step", ["epochs", "heads_of"], ids=["start", "batch"])
async def test_a_store_failure_before_the_batch_log_on_the_holder_answers_its_sender_writer_starting(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Through the listener, a start or a batch whose store fails before the batch's log
    answers 503 writer_starting, never a server error the sender would read as an outcome
    it cannot know: nothing of the write was sent. An unexpected failure there answers
    outcome_unknown:
    test_an_unexpected_failure_before_the_batch_log_on_the_holder_answers_outcome_unknown."""
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    _starts(monkeypatch, fakes)
    _fail_once(monkeypatch, shard_writes, step, BackendTimeoutError("the read timed out"))
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    cw._writers, sender = holder, cw._writers
    b = _bucket()
    b.started = False
    cw._writers = sender
    _through(monkeypatch, _as_holder(holder))
    with pytest.raises(cw.WriterStarting) as e:
        await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, [_write()], sync=True)
    assert type(e.value) is cw.WriterStarting and e.value.extra["retry_after_s"] == 1
    assert "batch" not in [log.kind for log in _logs(fakes)] and "segments" not in _tables(fakes)


@_NOT_A_STORE
async def test_an_unexpected_failure_before_the_batch_log_on_the_holder_answers_outcome_unknown(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cause: Callable[[pytest.MonkeyPatch, _Fakes, cw.Bucket], list[Entry]],
    error: type[Exception],
) -> None:
    """Through the listener, a failure before the batch's log that is neither a store
    failure nor one of the writer's own answers (`_NOT_A_STORE`) answers a server error,
    which the sender reads as outcome_unknown though nothing was sent: the answer does not
    say how far the holder's writer got, and a retry would meet the same failure. The
    holder logs the error at ERROR with its traceback."""
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    cw._writers, sender = holder, cw._writers
    b = _bucket()
    cw._writers = sender
    entries = cause(monkeypatch, fakes, b)
    _through(monkeypatch, _as_holder(holder))
    with pytest.raises(cw.OutcomeUnknown):
        await writer_client.forward(HOLDER_ADDRESS, "acme", "team", 0, entries, sync=True)
    assert "batch" not in [log.kind for log in _logs(fakes)] and "segments" not in _tables(fakes)
    assert not any(" failed: " in r.getMessage() for r in caplog.records) and b.batch == 0
    [record] = _listener_records(caplog)
    assert record.levelno == logging.ERROR
    assert record.exc_info is not None and record.exc_info[0] is error


@pytest.mark.parametrize(
    ("refusal", "answer"),
    [
        (None, writer_client.NamespaceMoved),
        (ErasureRunningError("this namespace is being deleted"), ErasureRunningError),
        (NamespaceRestoring(), NamespaceRestoring),
    ],
    ids=["moved", "dropping", "restoring"],
)
async def test_a_placement_refusal_while_a_bucket_starts_keeps_its_own_answer(
    fakes: _Fakes,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception | None,
    answer: type[Exception],
) -> None:
    """A placement guard's refusal of the withdrawn heads that close the last holder's
    batch answers as itself, with what the directory row, read again, says: namespace_moved,
    ERASURE_RUNNING for a dropping namespace, namespace_restoring for one being restored."""
    _starts(monkeypatch, fakes)

    async def guarded(_c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            raise RuntimeError("refused")

    async def read_for_write(_org: str, _ns: str) -> Directory:
        if refusal is not None:
            raise refusal
        return DIRECTORY

    monkeypatch.setattr(shard_writes, "insert", guarded)
    monkeypatch.setattr(
        cw, "is_throw_if_refusal", lambda e, m: m == content_placement.GUARD_MESSAGE
    )
    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    b = _bucket()
    b.started = False
    with pytest.raises(answer):
        await cw.write("acme", "team", 0, [_write()])
    assert b.key not in cw._writers.buckets and not b.started


async def test_a_live_row_of_this_process_with_no_bucket_is_never_forwarded_to(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A placement refusal lets the bucket go and leaves its row live, under this process's
    holder, until it expires unrenewed. A write meanwhile answers writer_starting until the
    row expires, and is never forwarded to this process's own address, which refuses it.
    While the process is still releasing the bucket, the retry comes in a sixth of the TTL,
    since the release frees the row."""
    b = _bucket()

    async def guarded(_c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            raise RuntimeError("refused")

    monkeypatch.setattr(shard_writes, "insert", guarded)
    monkeypatch.setattr(
        cw, "is_throw_if_refusal", lambda e, m: m == content_placement.GUARD_MESSAGE
    )
    own = leases.WriterRow(cw._writers.holder, b.lease.nonce, cw._writers.pod_address, 12.5)
    sent = _rows(monkeypatch, own)
    with pytest.raises(writer_client.NamespaceMoved):
        await cw.submit(DIRECTORY, [_write()])
    assert b.key not in cw._writers.buckets
    forwarded: list[httpx.Request] = []

    def not_holder(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        return httpx.Response(409, json={"detail": {"code": writer_client.NOT_HOLDER}})

    _through(monkeypatch, handler=not_holder)
    with pytest.raises(cw.WriterStarting) as e:
        await cw.submit(DIRECTORY, [_write()])
    assert forwarded == [] and e.value.extra["retry_after_s"] == 13
    assert sent == ["state"] and cw._writers.buckets == {}
    releasing = _bucket()
    releasing.stopping = True
    with pytest.raises(cw.WriterStarting) as e:
        await cw.submit(DIRECTORY, [_write()])
    assert forwarded == [] and e.value.extra["retry_after_s"] == 5
    assert sent == ["state", "state"] and cw._writers.buckets == {b.key: releasing}


async def test_submit_times_a_synchronous_write_and_routes_vectors_by_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timed: list[str] = []
    sent: list[tuple[str, int, int]] = []
    held = {0: _bucket(VECTORS_TWO, 0)}

    async def ready(_o: str, _n: str, bucket: int, _keys: Any) -> cw.Bucket:
        if bucket not in held:
            raise cw.NotHolder("x", HOLDER_ADDRESS)
        return held[bucket]

    async def write_on(b: cw.Bucket, part: Any, *, sync: bool) -> list[Any]:
        sent.append(("write", b.bucket, len(part)))
        return [None] * len(part)

    async def forward(address: str, _o: str, _n: str, bucket: int, part: Any, **_k: Any) -> Any:
        sent.append((address, bucket, len(part)))
        return [None] * len(part)

    async def vectors_on(b: cw.Bucket, part: Any) -> list[bool]:
        sent.append(("vectors", b.bucket, len(part)))
        return [True] * len(part)

    async def forward_vectors(address: str, _o: str, _n: str, bucket: int, part: Any) -> Any:
        sent.append((address, bucket, len(part)))
        return [False] * len(part)

    monkeypatch.setattr(metrics, "record_content_sync_write", lambda _s, o: timed.append(o))
    monkeypatch.setattr(cw, "_ready", ready)
    monkeypatch.setattr(cw, "_write_on", write_on)
    monkeypatch.setattr(cw, "_vectors_on", vectors_on)
    monkeypatch.setattr(writer_client, "forward", forward)
    monkeypatch.setattr(writer_client, "forward_vectors", forward_vectors)
    zero, one = _two_buckets()
    await cw.submit(VECTORS_TWO, [_write(zero), _write(one)], sync=False)
    assert timed == []
    await cw.submit(VECTORS_TWO, [_write(zero)])
    assert timed == ["answered"]
    uris = [f"doc://{i}" for i in range(64)]
    vectors = [_vector(1, uri=u) for u in uris]
    landed = await cw.submit_vectors(VECTORS_TWO, vectors)
    buckets = [content_directory.doc_bucket(v.doc_key, 2) for v in vectors]
    assert landed == [b == 0 for b in buckets]
    assert (HOLDER_ADDRESS, 1, buckets.count(1)) in sent
    assert ("vectors", 0, buckets.count(0)) in sent
    # A write that raises is timed too.
    held.clear()
    monkeypatch.setattr(writer_client, "forward", _refuse_forward)
    with pytest.raises(cw.WriterStarting):
        await cw.submit(VECTORS_TWO, [_write(zero)])
    assert timed == ["answered", "error"]


async def _refuse_forward(*_a: Any, **_k: Any) -> Any:
    raise cw.WriterStarting(5)


async def test_submit_sends_every_buckets_part_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each part waits for both to have started: one bucket at a time would time out."""
    started: list[int] = []
    both = asyncio.Event()
    held = {0: _bucket(VECTORS_TWO, 0), 1: _bucket(VECTORS_TWO, 1)}

    async def ready(_o: str, _n: str, bucket: int, _keys: Any) -> cw.Bucket:
        return held[bucket]

    async def part(b: cw.Bucket, n: int, answer: Any) -> list[Any]:
        started.append(b.bucket)
        if len(started) % 2 == 0:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        return [answer] * n

    async def write_on(b: cw.Bucket, found: Any, *, sync: bool) -> list[Any]:
        return await part(b, len(found), None)

    async def vectors_on(b: cw.Bucket, found: Any) -> list[bool]:
        return await part(b, len(found), b.bucket == 0)

    monkeypatch.setattr(cw, "_ready", ready)
    monkeypatch.setattr(cw, "_write_on", write_on)
    monkeypatch.setattr(cw, "_vectors_on", vectors_on)
    zero, one = _two_buckets()
    for sync in (False, True):
        both.clear()
        found = await cw.submit(VECTORS_TWO, [_write(one), _write(zero)], sync=sync)
        assert found == [None, None]
    both.clear()
    vectors = [_vector(1, uri=one), _vector(1, uri=zero)]
    assert await cw.submit_vectors(VECTORS_TWO, vectors) == [False, True]
    assert sorted(started) == [0, 0, 0, 1, 1, 1]


async def test_a_forwarded_vector_lands_through_the_holders_listener(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    holder = cw._Writers(pod_address=HOLDER_ADDRESS)
    sender = cw._writers
    cw._writers = holder
    b = _bucket(VECTORS)
    cw._writers = sender

    async def taken_elsewhere(_org: str, _ns: str, _bucket: int) -> cw.Bucket:
        raise cw.NotHolder(b.name, HOLDER_ADDRESS)

    monkeypatch.setattr(cw, "take", taken_elsewhere)
    _through(monkeypatch, _as_holder(holder))
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    assert await cw.submit_vectors(VECTORS, [_vector(100), _vector(90)]) == [True, False]
    [row] = _inserted(fakes)["vectors"]
    assert (row["content_version"], row["vector"], row["scale"]) == (100, [1, -2, 127], 0.5)
    assert (row["input_hmac"], row["hidden"], row["hidden_passage"]) == (b"\x07" * 32, 1, 9)
    assert b.batch == 1 and not b.vectors and sender.buckets == {}


async def test_the_listener_refuses_vectors_without_its_secret_or_bucket_or_a_readable_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    transport = httpx.ASGITransport(app=writer_listener.listener_app())
    body = {"org": "acme", "namespace": "team", "bucket": 0, "vectors": []}
    path = writer_client.VECTORS_PATH
    ok = {"authorization": "Bearer s3cret"}
    wide = {**cb.vector_to_wire(_vector(100))["d"], "values": [1, 2, 300]}
    malformed: list[dict[str, Any]] = [
        {"content": b"not json"},
        {"json": {"org": "acme", "namespace": "team", "bucket": 0}},
        {"json": {**body, "vectors": [{"d": wide}]}},
        {"json": {**body, "vectors": [{"d": []}]}},
    ]
    async with httpx.AsyncClient(transport=transport, base_url="http://writer") as client:
        wrong = {"authorization": "Bearer extractor-token"}
        assert (await client.post(path, json=body, headers=wrong)).status_code == 401
        answer = await client.post(path, json=body, headers=ok)
        assert answer.status_code == 409
        assert answer.json()["detail"]["code"] == writer_client.NOT_HOLDER
        _bucket(VECTORS)
        for sent in malformed:
            answer = await client.post(path, headers=ok, **sent)
            assert answer.status_code == 400
            assert answer.json()["detail"]["code"] == "BAD_REQUEST"
    # The sender raises the refusal as a server error that names no retry: nothing was
    # written, and the same body fails again.
    refusal = {"detail": {"code": "BAD_REQUEST", "message": "the forward's body is malformed"}}
    _through(monkeypatch, handler=lambda _r: httpx.Response(400, json=refusal))
    with pytest.raises(LoomServerError) as e:
        await writer_client.forward_vectors(HOLDER_ADDRESS, "acme", "team", 0, [_vector(1)])
    assert not isinstance(e.value, BackendUnavailableError)
    assert e.value.status_code == 500 and "retry_after_s" not in e.value.extra


# -- epochs and a change of bucket count -----------------------------------------------------


async def test_a_new_epoch_starts_above_every_bucket_of_its_namespace_and_closes_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted: list[Any] = []
    closed: list[tuple[int, int]] = []
    batches: list[int] = []
    unclosed = object()
    found = [shard_writes.Epochs(own=3, top=9), shard_writes.Epochs(own=0, top=4)]

    async def epochs(_c: Any, _o: int, _n: int, _b: int) -> shard_writes.Epochs:
        return found.pop(0)

    async def insert(_c: Any, table: str, rows: Any, token: str = "") -> None:
        assert rmt_carry.sent_under_lease()
        inserted.append((table, [r["epoch"] for r in rows]))

    async def close_epoch(_b: cw.Bucket, _shard: Any, own: int, epoch: int) -> object:
        # Before the take's epoch is inserted.
        assert inserted == []
        closed.append((own, epoch))
        return unclosed

    async def close_batch(b: cw.Bucket, _shard: Any, last: Any, own: int) -> None:
        # After it, and after the largest index is read: a close may intern above it.
        assert last is unclosed and inserted
        assert b.largest == index_range(0).start + 4
        batches.append(own)

    async def largest_index(*_a: Any) -> int:
        return index_range(0).start + 4

    monkeypatch.setattr(cw.group_store, "largest_index", largest_index)
    monkeypatch.setattr(shard_writes, "epochs", epochs)
    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(cw, "close_epoch", close_epoch)
    monkeypatch.setattr(cw, "close_batch", close_batch)
    b = _bucket()
    await cw._open_epoch(b, "shard")  # type: ignore[arg-type]
    assert (b.epoch, b.batch, inserted, closed) == (10, 0, [("writer_epochs", [10])], [(3, 10)])
    assert batches == [3]
    # A bucket with no epoch of its own has nothing to close.
    inserted.clear()
    await cw._open_epoch(b, "shard")  # type: ignore[arg-type]
    assert b.epoch == 5 and closed == [(3, 10)] and batches == [3]


async def test_a_head_change_names_the_writers_bucket_when_it_moves_the_group(
    fakes: _Fakes,
) -> None:
    """After a change of bucket count, bucket 1 writes a head of a version bucket 0 wrote:
    a new group's index is bucket 1's, and the head names bucket 1; the same group keeps
    the version's bucket, whose index its rows carry."""
    _, one = _two_buckets()
    fakes.heads = [_head(100, cb.head_version(1, 1), uri=one)]
    b = _bucket(TWO, 1)
    narrowed = cb.Entry(
        one,
        Op.METADATA,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        group=Group(b"\x01" * 16, DIRECT, '{"users":["a"]}'),
    )
    assert await cw.run(b, [narrowed]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert (head["writer_bucket"], head["access_group"]) == (1, b"\x01" * 16)
    assert "pass_marks" in _tables(fakes)
    [group] = _inserted(fakes)["access_groups"]
    assert group["bucket"] == 1
    fakes.calls.clear()
    same = cb.Entry(
        one,
        Op.METADATA,
        over=Read(100, cb.head_version(2, 1)),
        content_version=100,
        group=GROUP,
        head={"title": "t"},
    )
    fakes.heads = [_head(100, cb.head_version(2, 1), uri=one)]
    assert await cw.run(b, [same]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert head["writer_bucket"] == 0 and "pass_marks" not in _tables(fakes)


async def test_a_restore_that_indexes_again_names_the_writers_bucket(fakes: _Fakes) -> None:
    """After a change of bucket count, bucket 1 restores a version bucket 0 wrote: its
    postings carry bucket 1's group index, and so its head names bucket 1."""
    _, one = _two_buckets()
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted", uri=one)]
    b = _bucket(TWO, 1)
    restore = Entry(
        one,
        Op.RESTORE,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
    )
    assert await cw.run(b, [restore]) == [None]
    [head] = _inserted(fakes)["heads"]
    assert (head["state"], head["writer_bucket"], head["access_group"]) == ("live", 1, GROUP.id)
    for table in ("postings", "pair_postings"):
        found = _inserted(fakes)[table]
        assert found and all(p["group_index"] in index_range(1) for p in found), table


def test_a_bucket_change_keeps_every_document_on_its_shard() -> None:
    def entry(shards: tuple[ShardRange, ...], count: int, state: str = "active") -> Directory:
        return Directory(
            **{**DIRECTORY.__dict__, "shards": shards, "writer_buckets": count, "state": state}
        )

    change = content_directory.bucket_change
    assert change(entry((ShardRange(0, 0, 1),), 1), 4) == (ShardRange(0, 3, 1),)
    spread = entry((ShardRange(0, 7, 1), ShardRange(8, 15, 2)), 16)
    assert change(spread, 32) == (ShardRange(0, 15, 1), ShardRange(16, 31, 2))
    assert change(spread, 8) == (ShardRange(0, 3, 1), ShardRange(4, 7, 2))
    for count in (32, 8):
        after = Directory(
            **{**spread.__dict__, "shards": change(spread, count), "writer_buckets": count}
        )
        for i in range(256):
            key = doc_address(f"doc://{i}")
            assert after.shard_of(key) == spread.shard_of(key)
    refused = [
        (entry((ShardRange(0, 0, 1), ShardRange(1, 2, 2)), 3), 2),  # a range edge moves
        (entry((ShardRange(0, 0, 1),), 1), 17),  # past 16 on one shard
        (entry((ShardRange(0, 0, 1),), 1, "moving"), 2),
        (spread, 16),  # its own count: no change
    ]
    for found, count in refused:
        with pytest.raises(content_directory.ShardRefused):
            change(found, count)


def _moving(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """A fake of the read of a namespace's unfinished move: none while the list's one value
    is False."""
    moving = [False]

    async def fetchval(sql: str, *_args: Any) -> bool:
        assert sql == content_directory._OPEN_MOVE
        return moving[0]

    monkeypatch.setattr(pg, "fetchval", fetchval)
    return moving


async def test_a_bucket_change_stops_every_writer_then_writes_the_count_then_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps: list[tuple[str, Any]] = []
    moving = _moving(monkeypatch)
    fail = False
    unanswered: int | None = None
    # Each take waits for both to have started: one take at a time would time out.
    both = asyncio.Event()

    async def read_for_write(_org: str, _ns: str) -> Directory:
        return TWO

    async def take_for_operation(
        _org: str, _ns: str, bucket: int, *, entry: object = None, waited: bool = False
    ) -> leases.RowLease:
        steps.append(("take", bucket))
        if len([s for s in steps if s[0] == "take"]) % 2 == 0:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        if bucket == unanswered:
            raise cw.WriterStarting(30)
        return leases.RowLease(cw.lease_name(7, NS_ID, bucket), ttl_s=30)

    async def open_epoch(b: cw.Bucket, _shard: Any) -> None:
        steps.append(("close", b.bucket))

    async def shard(_b: Any) -> Any:
        return "shard"

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[str]:
        yield "w"

    async def set_writer_buckets(_w: str, found: Directory, count: int) -> Directory:
        steps.append(("count", count))
        if fail:
            raise content_directory.ShardRefused("changed")
        return Directory(**{**found.__dict__, "writer_buckets": count})

    async def hand_back(_org: str, _ns: str, buckets: Any) -> None:
        steps.extend(("release", b) for b in buckets)

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(cw, "take_for_operation", take_for_operation)
    monkeypatch.setattr(cw, "_open_epoch", open_epoch)
    monkeypatch.setattr(cw, "_shard", shard)
    monkeypatch.setattr(cw.content_directory, "writing", writing)
    monkeypatch.setattr(cw.content_directory, "set_writer_buckets", set_writer_buckets)
    monkeypatch.setattr(cw, "hand_back", hand_back)
    new = await cw.change_buckets("acme", "team", 4)
    assert new.writer_buckets == 4
    # Every take starts before any ends, so the namespace waits for its slowest take alone.
    assert steps[:5] == [("take", 0), ("take", 1), ("close", 0), ("close", 1), ("count", 4)]
    assert sorted(steps[5:]) == [("release", 0), ("release", 1)]
    steps.clear()
    both.clear()
    fail = True
    with pytest.raises(content_directory.ShardRefused):
        await cw.change_buckets("acme", "team", 4)
    assert sorted(steps[-2:]) == [("release", 0), ("release", 1)]
    steps.clear()
    with pytest.raises(content_directory.ShardRefused):
        await cw.change_buckets("acme", "team", 17)
    assert steps == []
    # An unfinished move refuses the change before any writer stops.
    moving[0] = True
    with pytest.raises(content_directory.ShardRefused, match="unfinished move"):
        await cw.change_buckets("acme", "team", 4)
    assert steps == []
    moving[0] = False
    # A holder that does not answer: the lease taken is handed back, and nothing changes.
    fail, unanswered = False, 1
    both.clear()
    with pytest.raises(cw.WriterStarting):
        await cw.change_buckets("acme", "team", 4)
    assert steps == [("take", 0), ("take", 1), ("release", 0)]


async def test_a_bucket_change_cancelled_inside_a_take_wait_holds_no_lease(
    monkeypatch: pytest.MonkeyPatch, writers: cw._Writers
) -> None:
    """A change cancelled, as a deadline cancels it, while its take waits out a holder that
    stopped unheard: no lease stays held or renewed, the row is left to expire, keeping that
    wait, and no epoch is closed."""
    monkeypatch.setattr(cw, "_ttl", lambda: 0.06)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 60.0)
    _rows(monkeypatch, UNHEARD)
    _moving(monkeypatch)
    released: list[str] = []
    closed: list[int] = []

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.name)
        return True

    async def open_epoch(b: cw.Bucket, _shard: Any) -> None:
        closed.append(b.bucket)

    monkeypatch.setattr(leases, "release_writer_row", release_row)
    monkeypatch.setattr(cw, "_open_epoch", open_epoch)
    holding = _signal_renewer(monkeypatch)
    changing = asyncio.create_task(cw.change_buckets("acme", "team", 2))
    await asyncio.wait_for(holding.wait(), 1)
    assert cw.operation_holds("acme", "team", 0)
    changing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await changing
    assert writers.operations == {}
    assert writers.renewer is not None
    await asyncio.wait_for(writers.renewer, 1)
    assert released == [] and closed == []


async def test_a_bucket_changes_close_that_fails_unanswered_ends_before_any_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close whose insert failed with its send unanswered, as a cut connection leaves it,
    waits until that send can no longer run before the lease is handed back."""
    steps: list[str] = []
    _moving(monkeypatch)

    async def read_for_write(_org: str, _ns: str) -> Directory:
        return DIRECTORY

    async def take_for_operation(
        _org: str, _ns: str, bucket: int, *, entry: object = None, waited: bool = False
    ) -> leases.RowLease:
        return leases.RowLease(cw.lease_name(7, NS_ID, bucket), ttl_s=30)

    async def open_epoch(b: cw.Bucket, _shard: Any) -> None:
        b.unanswered = cw._Unanswered(["q1"], time.monotonic())
        raise ConnectionResetError

    async def sends_over(b: cw.Bucket) -> None:
        steps.append(f"over:{b.unanswered is not None}")
        b.unanswered = None

    async def shard(_b: Any) -> Any:
        return "shard"

    async def hand_back(_org: str, _ns: str, buckets: Any) -> None:
        steps.extend(f"release:{b}" for b in buckets)

    monkeypatch.setattr(cw.content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(cw, "take_for_operation", take_for_operation)
    monkeypatch.setattr(cw, "_open_epoch", open_epoch)
    monkeypatch.setattr(cw, "_sends_over", sends_over)
    monkeypatch.setattr(cw, "_shard", shard)
    monkeypatch.setattr(cw, "hand_back", hand_back)
    with pytest.raises(ConnectionResetError):
        await cw.change_buckets("acme", "team", 2)
    assert steps == ["over:True", "release:0"]


# -- code rows and bitmap rows ---------------------------------------------------------------

NARROW = Group(b"\x01" * 16, DIRECT, '{"users":["ana@example.com"]}', members=(Member(b"a" * 16),))
VALUES = np.array([1, -2, 127], dtype=np.int8)


def _stored(version: int = 100, chunk: int = 0) -> vector_lists.ChunkVector:
    return vector_lists.ChunkVector(KEY, version, chunk, MODEL, VALUES)


def _bitmaps(f: _Fakes) -> dict[tuple[bytes, Any], tuple[list[int], int]]:
    return {
        (r["principal"], r["source"]): (r["indexes"], r["row_count"])
        for r in _inserted(f).get("access_principal_groups", [])
    }


async def test_a_returned_vectors_code_row_and_bitmap_rows_land_before_the_heads(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    results, landed = await cw._batch(b, [_write("doc://b")], [_vector(100)])
    assert results == [None] and landed == [True]
    order = _tables(fakes)
    assert order.index("vector_codes") < order.index("heads")
    assert order.index("access_principal_groups") < order.index("heads")
    [code] = _inserted(fakes)["vector_codes"]
    # Its version's group is GROUP, which the write beside it interns at bucket 0's first
    # index; a slice with no complete generation has one list.
    assert code == {
        "org_id": 7,
        "ns_id": NS_ID,
        "model": MODEL,
        "list": vector_lists.UNTRAINED_LIST,
        "doc_key": KEY,
        "content_version": 100,
        "chunk": 0,
        "code": list(sign_code(VALUES)),
        "group_index": 0,
    }
    assert ("stored_groups", [GROUP.id]) not in fakes.calls
    # The new document's chunk is queued, so only the returned vector's code row counts.
    assert _bitmaps(fakes) == {
        (PRINCIPAL_NAMESPACE, DIRECT): ([0], 1),
        (PRINCIPAL_ALL, DIRECT): ([0], 1),
    }
    # The log carries the bitmap rows and no code row, which a restore's replay codes again.
    [log] = _logs(fakes)
    logged = cb.rows_of(log.payload)
    assert "vector_codes" not in logged
    assert logged["access_principal_groups"] == _inserted(fakes)["access_principal_groups"]
    # The generations are read after the log, just before the code rows are sent.
    names = [n for n, _ in fakes.calls]
    assert names.index("log") < names.index("generations") < names.index("vector_codes")


async def test_a_returned_vectors_org_rows_land_with_its_code_row_before_the_heads(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The org holds a set: each coded chunk's rows under its org lists go in the same send
    as its code row, before the heads, and never in the log."""
    asked: list[Any] = []

    async def code_rows(org_id: int, ns_id: int, chunks: Any) -> list[dict[str, Any]]:
        asked.append((org_id, ns_id, [(c.vector.content_version, c.group_index) for c in chunks]))
        return [{"org_id": org_id, "ns_id": ns_id, "list": 1 << 24, "summed": 0}]

    monkeypatch.setattr(org_lists, "code_rows", code_rows)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    assert await cw._batch(b, [_write("doc://b")], [_vector(100)]) == ([None], [True])
    assert asked == [(7, NS_ID, [(100, 0)])]
    order = _tables(fakes)
    assert order.index("vector_codes_org") < order.index("heads")
    assert _inserted(fakes)["vector_codes_org"] == [
        {"org_id": 7, "ns_id": NS_ID, "list": 1 << 24, "summed": 0}
    ]
    [log] = _logs(fakes)
    assert "vector_codes_org" not in cb.rows_of(log.payload)


async def test_a_returned_vector_whose_group_the_shard_does_not_hold_gets_no_code_row(
    fakes: _Fakes,
) -> None:
    """Its version admits nobody: the vector of record lands, and no search reads it."""
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.groups = {}
    b = _bucket(VECTORS)
    assert await cw._batch(b, [], [_vector(100)]) == ([], [True])
    assert ("stored_groups", [GROUP.id]) in fakes.calls
    assert "vector_codes" not in _tables(fakes) and "vectors" in _tables(fakes)


async def test_a_narrowing_codes_the_versions_stored_vectors_under_the_new_groups_index(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.stored = [_stored(chunk=0), _stored(chunk=1), _stored(version=90)]
    b = _bucket(VECTORS)
    narrowed = Entry(
        URI, Op.METADATA, over=Read(100, cb.head_version(1, 1)), content_version=100, group=NARROW
    )
    assert await cw.run(b, [narrowed]) == [None]
    assert ("vectors_of", [(KEY, 100)]) in fakes.calls
    codes = _inserted(fakes)["vector_codes"]
    assert sorted((c["content_version"], c["chunk"], c["group_index"]) for c in codes) == [
        (100, 0, 0),
        (100, 1, 0),
    ]
    assert _inserted(fakes)["access_groups"][0]["access_group"] == NARROW.id
    assert _bitmaps(fakes) == {(b"a" * 16, DIRECT): ([0], 2), (PRINCIPAL_ALL, DIRECT): ([0], 2)}
    # A widening back to the namespace-wide group codes them again under its index.
    fakes.calls.clear()
    fakes.heads = [_head(100, cb.head_version(2, 1), access_group=NARROW.id)]
    widened = Entry(
        URI, Op.METADATA, over=Read(100, cb.head_version(2, 1)), content_version=100, group=GROUP
    )
    assert await cw.run(b, [widened]) == [None]
    codes = _inserted(fakes)["vector_codes"]
    assert {c["group_index"] for c in codes} == {1} and len(codes) == 2


async def test_a_restore_codes_its_kept_vectors_under_its_stored_group(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    fakes.stored = [_stored()]
    b = _bucket(VECTORS)
    restore = Entry(URI, Op.RESTORE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [restore]) == [None]
    [code] = _inserted(fakes)["vector_codes"]
    assert (code["content_version"], code["group_index"]) == (100, 0)
    assert ("stored_groups", [GROUP.id]) in fakes.calls
    assert _bitmaps(fakes)[(PRINCIPAL_NAMESPACE, DIRECT)] == ([0], 1)


async def test_a_head_that_keeps_its_state_and_group_codes_nothing(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.stored = [_stored()]
    b = _bucket(VECTORS)
    for head in ({"hidden_visible": [7]}, {"label_set_id": 3}, {"title": "t"}):
        fakes.calls.clear()
        change = Entry(
            URI,
            Op.METADATA,
            over=Read(100, fakes.heads[0].head_version),
            content_version=100,
            head=head,
        )
        assert await cw.run(b, [change]) == [None]
        names = [n for n, _ in fakes.calls]
        assert "vectors_of" not in names and "generations" not in names, head
        assert "vector_codes" not in names and "access_principal_groups" not in names, head
        fakes.heads = [_head(100, b.batch | b.epoch << 32)]


async def test_a_returned_vector_of_a_version_its_batch_narrows_takes_the_new_groups_index(
    fakes: _Fakes,
) -> None:
    """The version's stored group is not interned again for a vector the batch codes under
    the group its entry moves the version to."""
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    narrowed = Entry(
        URI, Op.METADATA, over=Read(100, cb.head_version(1, 1)), content_version=100, group=NARROW
    )
    assert await cw._batch(b, [narrowed], [_vector(100)]) == ([None], [True])
    assert ("stored_groups", [GROUP.id]) not in fakes.calls
    [interned] = _inserted(fakes)["access_groups"]
    assert interned["access_group"] == NARROW.id
    [code] = _inserted(fakes)["vector_codes"]
    assert code["group_index"] == interned["group_index"]


def _first(f: _Fakes, table: str) -> list[dict[str, Any]]:
    return next(v for n, v in f.calls if n == table)


async def test_the_holders_close_codes_a_narrowing_that_did_not_land_under_its_heads_group(
    fakes: _Fakes,
) -> None:
    """The narrowing's code rows landed and its head did not: the close codes the version
    again under the group of the head it kept, before the next batch, and a close whose
    code rows fail leaves the batch unclosed, to be closed again whole."""
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.stored = [_stored(chunk=0), _stored(chunk=1)]
    fakes.fail = "heads"
    b = _bucket(VECTORS)
    narrowed = Entry(
        URI, Op.METADATA, over=Read(100, cb.head_version(1, 1)), content_version=100, group=NARROW
    )
    with pytest.raises(cw.OutcomeUnknown):
        await cw.run(b, [narrowed])
    [narrow] = {c["group_index"] for c in _inserted(fakes)["vector_codes"]}
    assert b.unclosed is not None
    failed_at = b.unclosed.at
    fakes.held = {(KEY, 100): cb.head_version(1, 1)}
    fakes.fail = "vector_codes"
    fakes.calls.clear()
    with pytest.raises(RuntimeError, match="vector_codes insert failed"):
        await cw.run(b, [_write("doc://b")])
    assert b.unclosed is not None and b.unclosed.at == failed_at
    assert "log" not in [n for n, _ in fakes.calls]

    fakes.calls.clear()
    assert await cw.run(b, [_write("doc://b")]) == [None]
    names = [n for n, _ in fakes.calls]
    assert names.index("pass_marks") < names.index("vector_codes") < names.index("log")
    [wide] = _first(fakes, "access_groups")
    assert wide["access_group"] == GROUP.id and wide["group_index"] != narrow
    codes = _first(fakes, "vector_codes")
    assert sorted((c["chunk"], c["group_index"]) for c in codes) == [
        (0, wide["group_index"]),
        (1, wide["group_index"]),
    ]
    bitmaps = {(r["principal"], r["source"]): r for r in _first(fakes, "access_principal_groups")}
    assert bitmaps[(PRINCIPAL_NAMESPACE, DIRECT)]["row_count"] == 2
    # The version keeps its head: nothing to withdraw, and only the next batch's log.
    assert [log.head_version for log in _logs(fakes)] == [cb.head_version(2, 2)]


async def test_a_close_codes_nothing_again_for_a_version_whose_head_is_not_live(
    fakes: _Fakes,
) -> None:
    """A restore that did not land: the version stays deleted, and no head check passes the
    rows it coded."""
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    fakes.stored = [_stored()]
    fakes.fail = "heads"
    b = _bucket(VECTORS)
    restore = Entry(URI, Op.RESTORE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    with pytest.raises(cw.OutcomeUnknown):
        await cw.run(b, [restore])
    fakes.held = {(KEY, 100): cb.head_version(1, 1)}
    fakes.calls.clear()
    assert await cw.run(b, [_write("doc://b")]) == [None]
    names = [n for n, _ in fakes.calls]
    # The close read the version's heads, and coded nothing.
    assert names.count("heads_of") == 2 and "vector_codes" not in names


async def test_a_take_codes_a_narrowing_its_predecessor_left_unlanded_again(
    fakes: _Fakes,
) -> None:
    b = _bucket(VECTORS)
    b.epoch = 5
    at = cb.head_version(3, 7)
    fakes.heads = [_head(100, cb.head_version(2, 1))]
    fakes.held = {(KEY, 100): cb.head_version(2, 1)}
    fakes.stored = [_stored()]
    narrowed = {**_head_row(100, "live"), "head_version": at, "access_group": NARROW.id}
    payload = cb.payload({"heads": [narrowed]})
    last = batch_logs.Log(7, NS_ID, "acme", 0, at, "batch", True, payload, datetime.now(UTC))
    await cw.close_batch(b, "shard", last, 3)  # type: ignore[arg-type]
    # The mark, the code rows under the kept head's group, then the closing record; the
    # version has a head, so nothing is withdrawn.
    assert _tables(fakes) == [
        "pass_marks",
        "vector_codes",
        "access_groups",
        "access_principal_groups",
        "log",
    ]
    [wide] = _inserted(fakes)["access_groups"]
    assert wide["access_group"] == GROUP.id
    [code] = _inserted(fakes)["vector_codes"]
    assert (code["content_version"], code["group_index"]) == (100, wide["group_index"])
    [closing] = _logs(fakes)
    assert (closing.kind, closing.prev_landed) == ("closing", False)
    assert cb.rows_of(closing.payload).get("heads", []) == []


def _generation(generation: int, at: datetime, *, complete: bool = True) -> Any:
    return vector_lists.Generation(MODEL, generation, complete, at)


def _two_centres(generation: int) -> vector_lists.Centres:
    rows = [
        (vector_lists.list_id(generation, 0), [-100, 0, 0], 0.01),
        (vector_lists.list_id(generation, 1), [0, 0, 100], 0.01),
    ]
    return vector_lists.centres_of(generation, rows)


async def test_code_rows_join_the_nearest_list_of_the_newest_complete_generation(
    fakes: _Fakes,
) -> None:
    at = datetime(2026, 1, 1)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.generations = [_generation(1, at)]
    fakes.centres = {(MODEL, 1): _two_centres(1), (MODEL, 2): _two_centres(2)}
    b = _bucket(VECTORS)
    assert await cw._batch(b, [], [_vector(100)]) == ([], [True])
    [code] = _inserted(fakes)["vector_codes"]
    assert code["list"] == vector_lists.list_id(1, 1)
    assert [v for n, v in fakes.calls if n == "centres"] == [(MODEL, 1)]


async def test_while_a_generation_trains_a_code_row_joins_both_generations(
    fakes: _Fakes,
) -> None:
    at = datetime(2026, 1, 1)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    # Generation 2 trains: its centres are stored and its complete row is not.
    fakes.generations = [_generation(1, at), _generation(2, at, complete=False)]
    fakes.centres = {(MODEL, 1): _two_centres(1), (MODEL, 2): _two_centres(2)}
    b = _bucket(VECTORS)
    assert await cw._batch(b, [], [_vector(100)]) == ([], [True])
    codes = _inserted(fakes)["vector_codes"]
    assert sorted(c["list"] for c in codes) == [
        vector_lists.list_id(1, 1),
        vector_lists.list_id(2, 1),
    ]
    assert [v for n, v in fakes.calls if n == "centres"] == [(MODEL, 1), (MODEL, 2)]
    # With no complete generation the rows go to the one list and the training one.
    fakes.calls.clear()
    fakes.generations = [_generation(1, at, complete=False)]
    assert await cw._batch(b, [], [_vector(100)]) == ([], [True])
    codes = _inserted(fakes)["vector_codes"]
    assert sorted(c["list"] for c in codes) == [0, vector_lists.list_id(1, 1)]


async def test_the_lowest_bucket_on_a_shard_starts_a_training_check_at_most_every_interval(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.3)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    assert await cw._batch(b, [], [_vector(100)]) == ([], [True])
    assert b.training is not None
    await b.training
    [trainer] = fakes.trainings
    assert (trainer.entry, trainer.shard_id, trainer.nonce) == (VECTORS, 1, b.lease.nonce)
    assert trainer.held()
    # A batch within the interval leaves one check for its end, which the batches after it
    # share: the rows they land are checked though no batch follows.
    await cw._batch(b, [], [_vector(100)])
    pending = b.training
    assert pending is not None and not pending.done() and len(fakes.trainings) == 1
    await cw._batch(b, [], [_vector(100)])
    assert b.training is pending
    started = time.monotonic()
    await pending
    assert len(fakes.trainings) == 2 and b.training_checked >= started
    # A stopping bucket's training stops with it.
    b.stopping = True
    assert not trainer.held()


async def test_a_check_started_now_runs_at_once_within_the_interval(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    await cw._batch(b, [], [_vector(100)])
    assert b.training is not None
    await b.training
    # A batch now would leave its check for the interval's end; this one runs at once.
    cw.check_training_now(b, "shard")  # type: ignore[arg-type]
    assert b.training is not None
    await asyncio.wait_for(b.training, 5)
    assert len(fakes.trainings) == 2


async def test_a_batch_that_lands_while_a_check_runs_is_checked_after_it(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.2)
    go = asyncio.Event()

    async def training_check(trainer: Any) -> None:
        fakes.trainings.append(trainer)
        if len(fakes.trainings) == 1:
            await go.wait()

    monkeypatch.setattr(cw.vector_training, "run", training_check)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    await cw._batch(b, [], [_vector(100)])
    running = b.training
    await asyncio.sleep(0.05)
    assert running is not None and len(fakes.trainings) == 1
    # The running check read the slice before this batch landed: one more follows it, at
    # the interval's end, in the same task.
    await cw._batch(b, [], [_vector(100)])
    assert b.training is running
    go.set()
    await running
    assert len(fakes.trainings) == 2


async def test_two_slices_checks_run_side_by_side_in_a_process(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a training's sample and k-means run one at a time (`vector_training`): a check,
    # and a training's re-lists, run beside another slice's.
    running: list[int] = []
    most: list[int] = []
    go = asyncio.Event()

    async def training_check(trainer: Any) -> None:
        running.append(trainer.shard_id)
        most.append(len(running))
        await go.wait()
        running.remove(trainer.shard_id)

    monkeypatch.setattr(cw.vector_training, "run", training_check)
    spread = Directory(
        **{**DIRECTORY.__dict__, "shards": (ShardRange(0, 0, 1), ShardRange(1, 1, 2))}
        | {"writer_buckets": 2}
    )
    first, second = _bucket(spread, 0), _bucket(spread, 1)
    cw._check_training(first, "shard")  # type: ignore[arg-type]
    cw._check_training(second, "shard")  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert sorted(running) == [1, 2]
    go.set()
    await asyncio.gather(first.training, second.training)  # type: ignore[arg-type]
    assert most == [1, 2]


async def test_a_check_waiting_for_its_window_stops_when_its_lease_is_lost(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.2)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(VECTORS)
    await cw._batch(b, [], [_vector(100)])
    assert b.training is not None
    await b.training
    await cw._batch(b, [], [_vector(100)])
    pending = b.training
    assert pending is not None and not pending.done()
    # The renewal found the row taken over: the bucket is forgotten, its check with it.
    b.lease.lost = True
    cw._forget(b)
    await asyncio.gather(pending, return_exceptions=True)
    await asyncio.sleep(0.3)
    assert pending.cancelled() and len(fakes.trainings) == 1


async def test_a_training_check_runs_in_no_requests_context(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sync write runs its batch in the caller's task: a training it starts must not carry
    # the request's deadline, statement timeout or other state.
    seen: list[float] = []

    async def training_check(_trainer: Any) -> None:
        seen.append(ch.statement_timeout_var.get())

    monkeypatch.setattr(cw.vector_training, "run", training_check)
    b = _bucket()
    with ch.statement_timeout(7.0):
        cw._check_training(b, "shard")  # type: ignore[arg-type]
    assert b.training is not None
    await b.training
    assert seen == [0.0]


async def test_only_the_lowest_bucket_on_its_shard_checks_its_slice(fakes: _Fakes) -> None:
    spread = Directory(
        **{**DIRECTORY.__dict__, "shards": (ShardRange(0, 0, 1), ShardRange(1, 2, 2))}
        | {"writer_buckets": 3}
    )
    for bucket, checks in ((0, True), (1, True), (2, False)):
        b = _bucket(spread, bucket)
        cw._check_training(b, "shard")  # type: ignore[arg-type]
        assert (b.training is not None) is checks, bucket
        if b.training is not None:
            await b.training
    assert [t.shard_id for t in fakes.trainings] == [1, 2]


async def test_a_release_stops_its_training_and_an_idle_release_waits_for_it(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    released: list[str] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    async def release_row(lease: leases.RowLease) -> bool:
        released.append(lease.name)
        return True

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(leases, "release_writer_row", release_row)
    b = _bucket()
    b.training = asyncio.create_task(asyncio.sleep(3600))
    b.used_at = time.monotonic() - settings.content_writer_idle_release_seconds - 1
    # Idle, but a training runs under its lease: no idle release.
    await cw.renew_once()
    await asyncio.gather(*cw._writers.releasing)
    assert released == [] and not b.training.done()
    await cw.release(b)
    assert b.training.cancelled() and released == [b.name]


async def test_a_bucket_loads_its_centres_again_only_when_they_change(fakes: _Fakes) -> None:
    at = datetime(2026, 1, 1)
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    fakes.centres = {(MODEL, 1): _two_centres(1), (MODEL, 2): _two_centres(2)}
    b = _bucket(VECTORS)

    async def listed() -> int:
        fakes.calls.clear()
        await cw._batch(b, [], [_vector(100)])
        [code] = _inserted(fakes)["vector_codes"]
        return int(code["list"])

    fakes.generations = [_generation(1, at)]
    assert await listed() == vector_lists.list_id(1, 1)
    loads = [n for n, _ in fakes.calls].count
    assert loads("generations") == 1 and loads("centres") == 1
    # Unchanged: the bucket keeps the centres it holds.
    assert await listed() == vector_lists.list_id(1, 1)
    assert [n for n, _ in fakes.calls].count("centres") == 0
    # A recompute moved the generation's newest `ins_time`: it loads them again.
    fakes.generations = [_generation(1, datetime(2026, 1, 2))]
    fakes.centres[(MODEL, 1)] = vector_lists.centres_of(
        1, [(vector_lists.list_id(1, 3), [1, -1, 100], 0.01)]
    )
    assert await listed() == vector_lists.list_id(1, 3)
    assert [v for n, v in fakes.calls if n == "centres"] == [(MODEL, 1)]
    # A new complete generation replaces it.
    fakes.generations = [_generation(1, at), _generation(2, at)]
    assert await listed() == vector_lists.list_id(2, 1)
    assert list(b.lists.loaded) == [(MODEL, 2)]
