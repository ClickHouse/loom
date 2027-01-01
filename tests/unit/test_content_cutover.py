"""The content tier's cutover copy of one document, pure
(server/knowledge/domain/content_cutover.py): the source it is sealed under, the version its
head serves and each version's state, its segments cut from its text or rebuilt from its
chunks with its hidden passages kept, its vector of record cut from the provider's vector,
its head's plain columns and sealed metadata, main's content hash, and the verify's
checksum. Then an org's cutover (server/knowledge/app/content_cutover.py): every namespace
tried, each refusal logged as it is found and the refused namespaces counted and listed
within a bound in one error, a copy started again logged by the quoted namespace, and a
directory row a stopped copy made that names anything but the run's model alone set to the
run's model alone, or the run ended when another writer changed the row. The per-document
tables' rows as the copy carries them and the erasure waits it carries or refuses before
the namespace is placed. Then the run (server/knowledge/app/content_cutover_run.py): nothing
under ClickHouse alone, a rebuild under the run's lease, a shard lost only when it answers
without its tables or copies, whether it connects or queries first, a copy run again while
main holds documents of a namespace with no verified copy, that namespace alone and with the
last end cleared before it, refused for one whose shard may hold writes served since the
first end, the first end recorded before the last, a rebuild's replay from the first end
and its refusal once the batch logs no longer reach back to it, step 8's check of the copies
after each backup and its backups again after a new copy, and step 9's refusals."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import (
    ch,
    content_directory,
    content_placement,
    leases,
    pg,
    pg_cursors,
    shard_replaced_tables,
)
from server.core.content_backups import BATCH_LOG_DAYS
from server.core.content_directory import Entry
from server.core.errors import BackendUnavailableError
from server.core.hashing import sha256_document_text
from server.core.listed_names import LISTED_BYTES, quoted_scope
from server.knowledge.app import content_cutover, content_cutover_run, content_restore
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_postings, segments
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan, passage_sha256
from server.knowledge.domain.sources import mirror_uri, source_id_tag, source_tag
from server.knowledge.store import batch_logs, content_restores, shard_writes
from server.knowledge.store import content_cutover as cutover_store
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 3, 4, 5, 6, 7)
KEY = doc_address("doc://a")


def _chunks(text: str, *, starts: bool = True) -> list[cc.OldChunk]:
    out, at = [], 0
    for i, line in enumerate(text.splitlines(keepends=True)):
        out.append(cc.OldChunk(i, line, start=at if starts else None))
        at += len(line)
    return out


def test_the_head_is_live_or_deleted_and_every_earlier_version_superseded() -> None:
    assert cc.copied_versions([1, 5, 9, 12], 9, None, deleted=False) == {
        1: ("superseded", 1),
        5: ("superseded", 5),
        9: ("live", 9),
    }
    assert cc.copied_versions([5, 9], 9, 9, deleted=True) == {
        5: ("superseded", 5),
        9: ("deleted", 9),
    }
    # A head with no chunk rows still has its head, holding none.
    assert cc.copied_versions([], 3, None, deleted=False) == {3: ("live", None)}


def test_a_head_holds_the_chunks_its_commit_recorded_else_the_newest_below_it() -> None:
    """Fails when a metadata edit, a list refresh or a delete's tombstone, which commit a
    version that keeps an earlier one's chunks, is copied as a head with no chunks."""
    # Recorded for the head's revision: that version, even below a newer one with chunks.
    assert cc.served([5, 9, 12], 15, 9) == 9
    # A commit at 15 that recorded none serves the newest at or below it.
    assert cc.served([5, 9, 20], 15, None) == 9
    # Main keeps none of the recorded version, or none at all: no chunks.
    assert cc.served([5], 15, 9) is None
    assert cc.served([], 15, None) is None
    # A metadata edit at 15 over the chunks of 9: the head keeps its own version and holds
    # 9's chunks; 9 is no head of its own, and 12, never served, is left out.
    assert cc.copied_versions([5, 9, 12], 15, 9, deleted=False) == {
        5: ("superseded", 5),
        15: ("live", 9),
    }
    # A tombstone at 15 over the chunks of 9: the deleted head holds them.
    assert cc.copied_versions([5, 9], 15, 9, deleted=True) == {
        5: ("superseded", 5),
        15: ("deleted", 9),
    }


def test_a_document_is_sealed_under_the_source_its_tags_or_address_name() -> None:
    """Fails when a mirrored copy, tagged `source-id:<id>` in its namespace's mirror, or an
    inactive source's document is filed under the direct writes' source."""
    wiki, drive, crawl = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    sources = cc.Sources(
        by_name={"wiki": (wiki, False), "crawl": (crawl, False)},
        by_id={str(wiki): (wiki, False), str(drive): (drive, True), str(crawl): (crawl, False)},
    )
    assert cc.source_of([source_tag("wiki")], "doc://a", sources) == (wiki, False)
    copy = mirror_uri("gdrive://file/1", str(drive))
    assert cc.source_of([source_id_tag(str(drive)), "kb"], copy, sources) == (drive, True)
    # A copy with no tag is known by its address's end.
    assert cc.source_of([], copy, sources) == (drive, True)
    assert cc.source_of([source_tag("gone")], "doc://b", sources) == (DIRECT, False)
    assert cc.source_of([source_id_tag(str(uuid.uuid4()))], "doc://c#x", sources) == (
        DIRECT,
        False,
    )
    assert cc.source_of([], "doc://d", sources) == (DIRECT, False)


def test_segments_are_cut_from_the_text_by_the_chunks_windows() -> None:
    text = "alpha line\nbeta line\ngamma\n"
    found = cc.version_segments(_chunks(text), text)
    assert segments.join(found) == text
    assert [(s.window_start, s.window_end) for s in found] == [(0, 11), (11, 21), (21, 27)]
    # Chunks with no stored start are found in the text in order.
    assert segments.join(cc.version_segments(_chunks(text, starts=False), text)) == text


def test_a_segment_keeps_its_chunks_heading_level_index_and_noise_label() -> None:
    """Fails when the copy drops what main's outline and the stack's noise filter read
    from a chunk's metadata: its heading's level and index, and its noise label."""
    text = "## Setup\nfirst\n## Setup\nsecond\n"
    chunks = [
        cc.OldChunk(0, "first\n", start=9, path=("Setup",), depth=2),
        cc.OldChunk(1, "second\n", start=24, path=("Setup",), depth=2, section_idx=1, noise=True),
    ]
    for found in (cc.version_segments(chunks, text), cc.version_segments(chunks)):
        kept = [(s.path, s.depth, s.section_idx, s.noise) for s in found]
        assert kept == [(("Setup",), 2, 0, False), (("Setup",), 2, 1, True)]


def test_the_copy_reads_a_chunks_metadata_as_mains_outline_does() -> None:
    """Fails when the copy parses a chunk's metadata apart from `read_structure`: a bool or
    negative level, index or start reads as none, an empty heading is no part of the path,
    and metadata that does not parse reads empty."""
    row = {"chunk_idx": 2, "content": "x", "context": "", "hidden": 0, "hidden_reason": "",
           "hidden_passage": ""}  # fmt: skip
    meta = {"section_path": ["Ops", ""], "section_depth": True, "section_idx": -1,
            "char_start": True, "speakers": ["Ana"], "noise": True}  # fmt: skip
    c = cutover_store._chunk({**row, "chunk_metadata": json.dumps(meta)})
    assert (c.start, c.path, c.depth, c.section_idx, c.speakers, c.noise) == (
        None,
        ("Ops",),
        0,
        0,
        ("Ana",),
        True,
    )
    assert cutover_store._chunk({**row, "chunk_metadata": "not json"}) == cc.OldChunk(2, "x")


def test_a_version_without_its_text_is_rebuilt_from_its_chunks() -> None:
    text = "one\ntwo\nthree\n"
    assert segments.join(cc.version_segments(_chunks(text))) == text
    # Chunks the text does not hold rebuild the version from the chunks too.
    assert segments.join(cc.version_segments(_chunks(text), "other text")) == text
    # Overlapping windows at their starts; a gap before a chunk reads as spaces.
    overlapping = [cc.OldChunk(0, "abcdef", start=0), cc.OldChunk(1, "defgh", start=3)]
    assert cc.rebuilt(overlapping) == ("abcdefgh", [0, 3])
    assert cc.rebuilt([cc.OldChunk(0, "ab", start=0), cc.OldChunk(1, "cd", start=4)]) == (
        "ab  cd",
        [0, 4],
    )
    # Blocks with no start are joined a line apart, as main joins a file's blocks.
    blocks = [cc.OldChunk(0, "first block"), cc.OldChunk(1, "second block")]
    assert cc.rebuilt(blocks) == ("first block\nsecond block", [0, 12])


def test_a_hidden_passage_stays_hidden() -> None:
    secret = "the code is 1234"
    text = f"intro\n{secret}\noutro\n"
    mark = ChunkMark("secret", passage_sha256(secret), 1)
    chunks = _chunks(text)
    chunks[1] = cc.OldChunk(1, chunks[1].text, start=chunks[1].start, mark=mark)
    start = text.index(secret)
    span = HiddenSpan(passage_sha256(secret), "secret", "", start, start + len(secret))
    with_text = cc.version_segments(chunks, text, [span])
    assert [s.hidden for s in with_text] == [0, 1, 0]
    assert with_text[1].spans == (span,)
    # Rebuilt, the hidden chunk's passage covers its whole window.
    rebuilt = cc.version_segments(chunks)
    [kept] = rebuilt[1].spans
    assert (kept.passage_sha256, kept.start, kept.end) == (mark.passage, 6, 23)
    # Two hidden chunks in a row keep their passages apart.
    both = [
        cc.OldChunk(0, "abcdef", start=0, mark=ChunkMark("secret", passage_sha256("p0"), 1)),
        cc.OldChunk(1, "defgh", start=3, mark=ChunkMark("secret", passage_sha256("p1"), 1)),
    ]
    spans = [(h.start, h.end) for s in cc.version_segments(both) for h in s.spans]
    assert spans == [(0, 3), (3, 8)]


def test_a_live_version_gets_its_pairs_with_its_postings() -> None:
    """The copy indexes a live version as a write does: the postings, pairs and
    `chunk_terms` rows of its segments under its group's index, a hidden chunk's rows with
    its passage."""
    secret = "the vault code"
    text = f"quarterly numbers\n{secret}\n"
    mark = ChunkMark("secret", passage_sha256(secret), 1)
    chunks = _chunks(text)
    chunks[1] = cc.OldChunk(1, chunks[1].text, start=chunks[1].start, mark=mark)
    start = text.index(secret)
    span = HiddenSpan(passage_sha256(secret), "secret", "", start, start + len(secret))
    found = cc.version_segments(chunks, text, [span])
    passage = found[1].hidden_passage
    assert passage
    out = content_cutover._Page(_row((RUN_MODEL,)), RUN_MODEL, 1024)
    content_cutover._index(out, KEY, 5, found, ["", ""], 3)
    term_id = content_postings.term_id
    assert {
        (p["term"], p["content_version"], p["group_index"], p["hidden"], p["hidden_passage"])
        for p in out.rows["pair_postings"]
    } == {
        (term_id("quarterly numbers"), 5, 3, 0, 0),
        (term_id("the vault"), 5, 3, 1, passage),
        (term_id("vault code"), 5, 3, 1, passage),
    }
    words = [content_postings.Posting(**p) for p in out.rows["postings"]]
    assert {p.term for p in words} == {
        content_postings.CORPUS_TERM,
        *(term_id(w) for w in ("quarterly", "numbers", "the", "vault", "code")),
    }
    assert out.rows["chunk_terms"] == cb.chunk_terms(KEY, words)


def test_the_vector_of_record_is_the_renormalised_prefix_as_int8() -> None:
    assert cc.vector_of_record((), 4) is None
    vector = cc.vector_of_record([3.0, 4.0, 100.0], 2)
    assert vector is not None
    assert vector.values.tolist() == [95, 127]
    assert math.isclose(vector.scale, 0.8 / 127, rel_tol=1e-6)
    with pytest.raises(ValueError):
        cc.vector_of_record([1.0], 2)


def test_the_head_row_splits_into_plain_columns_and_sealed_metadata() -> None:
    passage = passage_sha256("seen")
    row = {
        "title": "T",
        "tags": ["a", "b"],
        "user_id": "ana",
        "retention_days": 7,
        "hidden_visible": [passage],
        "protected_at": datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=2))),
        "hidden_checked": True,
        "access_json": "{}",
        "content": "the text",
        "metadata": '{"k": 1}',
        "superseded_at": AT,
        "format": "md",
        "description": "what this doc is",
        "change_note": "fixed typo",
        "hidden_json": "[]",
    }
    plain = cc.head_columns(row)
    assert plain == {
        "title": "T",
        "tags": ["a", "b"],
        "user_id": "ana",
        "retention_days": 7,
        "hidden_visible": [segments.passage_id(passage)],
        "protected_at": datetime(2026, 1, 1, 10),
        "hidden_checked": 1,
    }
    # The description and the change note, which no segment holds, are sealed too.
    assert cc.sealed_fields(row) == {
        "metadata": '{"k": 1}',
        "superseded_at": AT.isoformat(),
        "format": "md",
        "description": "what this doc is",
        "change_note": "fixed typo",
    }
    assert cc.head_columns({"protected_at": "2026-01-01T10:00:00+00:00"}) == {
        "protected_at": datetime(2026, 1, 1, 10)
    }


def test_the_content_hash_is_mains_of_the_title_and_text() -> None:
    assert cc.text_hash({"title": "T"}, "body\n") == sha256_document_text("T\nbody\n")
    assert cc.text_hash({}, "") == sha256_document_text("\n")


def test_a_head_hashes_its_copied_text_only_where_it_is_mains() -> None:
    """Fails when a live head with no chunks or one rebuilt from its chunks gets a hash, or
    when a purged tombstone or a head stored without a hash is hashed from its segments."""
    copied = sha256_document_text("T\nbody\n")
    row = {"title": "T", "content": "body\n", "content_sha256": copied}
    assert cc.head_hash(row, "body\n", purged=False) == copied
    # Segments that hold main's text are hashed as copied, so a stored hash of other text
    # shows as a verify difference.
    assert cc.head_hash({**row, "content_sha256": "f" * 64}, "body\n", purged=False) == copied
    assert cc.head_hash({**row, "content_sha256": ""}, "body\n", purged=False) == ""
    # A purged tombstone keeps main's hash as stored.
    assert cc.head_hash({**row, "content_sha256": "f" * 64}, "", purged=True) == "f" * 64
    # Any other head whose segments are not main's text gets none: no chunks, or rebuilt.
    assert cc.head_hash(row, "", purged=False) is None
    assert cc.head_hash(row, "body\nrebuilt\n", purged=False) is None
    assert cc.head_hash({**row, "content_sha256": ""}, "", purged=False) is None


def test_the_checksum_sums_each_rows_digest() -> None:
    row = (b"k" * 16, 7, "live", "sha")
    digest = hashlib.sha256(b"k" * 16 + b"\x1f7\x1flive\x1fsha").digest()
    one = int.from_bytes(digest[:8], "little")
    assert cc.checksum([row]) == one
    assert cc.checksum([row, row]) == (2 * one) % 2**64
    assert cc.checksum([]) == 0


# -- an org's cutover ---------------------------------------------------------------------


def _org(
    monkeypatch: pytest.MonkeyPatch,
    fails: Mapping[str, Exception],
    registered: Sequence[str] = ("a", "c"),
    synced: Sequence[str] = ("a", "b"),
) -> list[str]:
    """An org of the namespaces `registered` and `synced` name, each copied but those
    `fails` names, which raise what it holds; the namespaces `cutover_org` tries, in
    order."""
    tried: list[str] = []

    async def registered_namespaces(_org: str) -> list[str]:
        return list(registered)

    async def synced_namespaces(_consumer: str, _org: str) -> list[str]:
        return list(synced)

    async def cutover_namespace(_org: str, namespace: str) -> bool:
        tried.append(namespace)
        if namespace in fails:
            raise fails[namespace]
        return True

    monkeypatch.setattr(cutover_store, "namespaces", registered_namespaces)
    monkeypatch.setattr(pg_cursors, "namespaces", synced_namespaces)
    monkeypatch.setattr(content_cutover, "cutover_namespace", cutover_namespace)
    return tried


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == content_cutover.__name__]


async def test_an_orgs_cutover_tries_every_namespace_and_names_each_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the first namespace that does not verify ends the org's cutover: an org
    with refusals in N namespaces would take N full-stop boots to find them all. Each
    refusal is logged whole, and the error after the last names the namespaces."""
    first = content_cutover.CutoverMismatch("'acme/a' did not verify: (main, shard) {}")
    last = content_cutover.CutoverMismatch("'acme/c': no sealing key for source x")
    tried = _org(monkeypatch, {"a": first, "c": last})
    caplog.set_level(logging.WARNING, logger=content_cutover.__name__)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover.cutover_org("acme")
    assert tried == ["a", "b", "c"]
    assert _logged(caplog) == [f"content cutover: {first}", f"content cutover: {last}"]
    assert str(refused.value) == (
        "namespaces that did not verify, 2 in all, each refusal logged: 'acme/a', 'acme/c'"
    )


async def test_an_orgs_refused_namespaces_are_listed_within_the_bound_on_listed_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the error after the last namespace lists every refused namespace with no
    bound, so an org of thousands of namespaces raises an error of megabytes, or ends its
    list with no sign that more were left out: three namespaces, each of whose quoted
    names fits the bound alone but no two together."""
    names = [f"{c}-" + "x" * (LISTED_BYTES // 2) for c in "abc"]
    fails = {n: content_cutover.CutoverMismatch(f"{quoted_scope('acme', n)}: x") for n in names}
    _org(monkeypatch, fails, registered=names, synced=())
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover.cutover_org("acme")
    assert str(refused.value) == (
        "namespaces that did not verify, 3 in all, each refusal logged: "
        f"{quoted_scope('acme', names[0])}, ..."
    )


async def test_an_orgs_cutover_stops_at_a_failure_that_is_no_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure that is no refusal, such as a shard that does not answer, ends the org's
    cutover at once; the rest of its namespaces wait for the next run."""
    tried = _org(monkeypatch, {"a": OSError("shard 3 does not answer")})
    with pytest.raises(OSError, match="does not answer"):
        await content_cutover.cutover_org("acme")
    assert tried == ["a"]


async def test_a_refusal_before_a_failure_that_ends_the_run_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a namespace's refusal is kept only for the error after the last
    namespace, so a later failure that ends the run, such as a shard that does not answer,
    loses it and the next run copies that namespace again to find it."""
    refusal = content_cutover.CutoverMismatch("'acme/a' did not verify: (main, shard) {}")
    tried = _org(monkeypatch, {"a": refusal, "b": OSError("shard 3 does not answer")})
    caplog.set_level(logging.WARNING, logger=content_cutover.__name__)
    with pytest.raises(OSError, match="does not answer"):
        await content_cutover.cutover_org("acme")
    assert tried == ["a", "b"]
    assert _logged(caplog) == [f"content cutover: {refusal}"]


# -- a directory row a stopped copy made --------------------------------------------------

RUN_MODEL = "prefix:1024:new"


def _row(models: tuple[str, ...], retired: tuple[str, ...] = ()) -> Entry:
    return Entry(
        "acme",
        "it's\nteam",
        org_id=7,
        ns_id=11,
        shards=content_directory.one_entry(3, 1),
        state="active",
        generation=1,
        writer_buckets=1,
        models=models,
        retired=retired,
    )


async def test_a_restarted_copy_logs_its_namespace_quoted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the line of a copy started again from the start names the namespace and
    org bare, where a quote mark or a line break in the name reads as other text."""
    entry = _row(())
    namespace = entry.namespace

    class Stop(Exception):
        pass

    async def not_done(_org: str, _namespace: str) -> bool:
        return False

    async def made_before(_org: str, _namespace: str) -> tuple[Entry, bool]:
        return entry, False

    async def writer_client(shard: int) -> object:
        assert shard == 3
        return object()

    async def delete_pairs(*_: Any) -> None:
        raise Stop

    async def no_waits(_org: str, _namespace: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(cutover_store, "done", not_done)
    monkeypatch.setattr(cutover_store, "waiting", no_waits)
    monkeypatch.setattr(content_cutover, "_place", made_before)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_restores, "delete_pairs", delete_pairs)
    caplog.set_level(logging.INFO, logger=content_cutover.__name__)
    with pytest.raises(Stop):
        await content_cutover.cutover_namespace("acme", namespace)
    assert _logged(caplog) == [
        "content cutover: copying 'acme/it\\x27s\\nteam' again from the start"
    ]


def _made_before(
    monkeypatch: pytest.MonkeyPatch, row: Entry, written: Entry | None
) -> dict[str, list[Any]]:
    """A namespace whose directory row `row` a stopped copy made, which `set_models` answers
    with `written`; the calls `_place` makes to `set_models` and `insert_placement`."""
    calls: dict[str, list[Any]] = {"set_models": [], "insert_placement": []}
    w = object()

    @asynccontextmanager
    async def transaction() -> AsyncIterator[object]:
        yield object()

    @asynccontextmanager
    async def writing() -> AsyncIterator[object]:
        yield w

    async def place(_conn: object, org: str, names: list[str], *, models: Any) -> list[Entry]:
        assert (org, names, models) == ("acme", [row.namespace], (RUN_MODEL,))
        return []

    async def read_for_write(org: str, namespace: str) -> Entry:
        assert (org, namespace) == ("acme", row.namespace)
        return row

    async def set_models(
        at: object, entry: Entry, models: list[str], retired: list[str]
    ) -> Entry | None:
        assert at is w
        calls["set_models"].append((entry, models, retired))
        return written

    async def insert_placement(entries: list[Entry]) -> None:
        calls["insert_placement"].append(entries)

    monkeypatch.setattr(type(settings), "content_provider_model", lambda _self: RUN_MODEL)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(content_directory, "place", place)
    monkeypatch.setattr(content_directory, "read_for_write", read_for_write)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "set_models", set_models)
    monkeypatch.setattr(content_placement, "insert_placement", insert_placement)
    return calls


@pytest.mark.parametrize(
    ("models", "retired"),
    [
        (("prefix:1024:old",), ()),
        ((RUN_MODEL,), ("prefix:1024:old",)),
        ((RUN_MODEL, "prefix:1024:old"), ()),
    ],
    ids=("another model", "retires one", "switches to another"),
)
async def test_a_stopped_copys_row_is_set_to_the_runs_model_alone(
    monkeypatch: pytest.MonkeyPatch, models: tuple[str, ...], retired: tuple[str, ...]
) -> None:
    """Fails when a namespace refused under one served model keeps that model in its
    directory row once the served embedder changes, so every later run reads main under
    the old model and refuses again: a row under another model, one under the run's that
    retires another, and one switching to another are each set to the run's model alone."""
    row = _row(models, retired)
    written = replace(row, models=(RUN_MODEL,), retired=(), generation=2)
    calls = _made_before(monkeypatch, row, written)
    assert await content_cutover._place("acme", row.namespace) == (written, False)
    assert calls == {"set_models": [(row, [RUN_MODEL], [])], "insert_placement": [[written]]}


async def test_a_row_under_the_runs_model_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a row that already names the run's model alone is written again, which
    tells every reader of the org's directory to read it again for nothing."""
    row = _row((RUN_MODEL,))
    calls = _made_before(monkeypatch, row, None)
    assert await content_cutover._place("acme", row.namespace) == (row, False)
    assert calls == {"set_models": [], "insert_placement": [[row]]}


async def test_a_row_another_writer_changed_ends_the_cutover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row another writer changed since the cutover read it is copied under
    the model it read, or placed: the compare-and-set's refusal ends the run."""
    row = _row(("prefix:1024:old",))
    calls = _made_before(monkeypatch, row, None)
    with pytest.raises(RuntimeError) as changed:
        await content_cutover._place("acme", row.namespace)
    assert not isinstance(changed.value, content_cutover.CutoverMismatch)
    assert str(changed.value) == (
        "'acme/it\\x27s\\nteam': its directory row changed since the cutover read it"
    )
    assert calls == {"set_models": [(row, [RUN_MODEL], [])], "insert_placement": []}


# -- the per-document tables ----------------------------------------------------------------


def _columns(path: str, prefix: str) -> dict[str, set[str]]:
    """Each table's columns in a schema file."""
    text = (ROOT / path).read_text()
    found = re.finditer(
        rf"CREATE TABLE (?:IF NOT EXISTS )?{prefix}(\w+)\n\((.*?)\n\)\n", text, re.S
    )
    return {m[1]: set(re.findall(r"^\s+`(\w+)`", m[2], re.M)) for m in found}


def test_each_carried_table_keeps_the_cells_columns_sealed_or_left_out_as_named() -> None:
    """Fails when a per-document table gains a text column its shard seals, or one it
    leaves out, that the copy does not name: the copy would then send a column the shard
    lacks, or the text plain."""
    cell = _columns("schemas/schema.sql", r"loom\.")
    shard = _columns("schemas/content_schema.sql", "")
    ids = {"org_id", "ns_id", "doc_key", "content_version", "ins_time"}
    for table in content_cutover.CARRIED_TABLES:
        sealed = set(cc.SEALED_COLUMNS.get(table, ()))
        kept = cell[table] - cc.UNKEPT_COLUMNS.get(table, frozenset()) - sealed
        expected = kept | {f"{c}_enc" for c in sealed} | ids
        if table in ("document_facets", "document_facet_items"):
            # A facet keeps its value's keyed HMAC beside the sealed value.
            expected.add("value")
        assert shard[table] == expected, table


def test_the_carried_tables_are_the_per_document_tables_the_guard_names() -> None:
    assert set(content_cutover.CARRIED_TABLES) == {
        t for t in cb.PER_DOCUMENT if f"loom.{t}" in shard_replaced_tables.GUARDED
    }
    assert "item_links" not in content_cutover.CARRIED_TABLES
    assert "document_parses" in content_cutover.CARRIED_TABLES


def _hmacs(values: Sequence[str]) -> list[str]:
    return [f"h({v})" for v in values]


def test_a_carried_row_names_its_text_under_its_sealed_columns_and_drops_the_label() -> None:
    row = {
        "org": "acme",
        "namespace": "docs",
        "source_uri": "doc://a",
        "section_path": ("A", "B"),
        "parts": [{"at": datetime(2026, 1, 2, tzinfo=UTC)}],
        "label_set_id": 7,
        "reach_removed": 1,
        "withheld": 0,
        "cause": "x",
    }
    assert cc.carried_row("document_marks", row, _hmacs) == {
        "source_uri": "doc://a",
        "section_path_enc": ["A", "B"],
        "parts_enc": [{"at": "2026-01-02T00:00:00+00:00"}],
        "cause": "x",
    }


def test_a_text_facet_keeps_an_hmac_of_its_value_and_a_typed_one_its_value() -> None:
    text = {"value": "Finance", "value_type": "keyword", "explain": ""}
    number = {"value": "12", "value_type": "number", "explain": ""}
    assert cc.carried_row("document_facets", text, _hmacs)["value"] == "h(Finance)"
    assert cc.carried_row("document_facets", text, _hmacs)["value_enc"] == "Finance"
    assert cc.carried_row("document_facet_items", number, _hmacs)["value"] == "12"


def test_a_turn_keeps_an_hmac_of_each_speaker_key() -> None:
    turn: dict[str, Any] = {c: "" for c in cc.SEALED_COLUMNS["discussion_turns"]}
    turn |= {"speaker_keys": ["ann", "bob"], "topic": "t"}
    carried = cc.carried_row("discussion_turns", turn, _hmacs)
    assert carried["speaker_keys"] == ["h(ann)", "h(bob)"]
    assert carried["topic_enc"] == "t"
    assert "topic" not in carried


@pytest.mark.parametrize(
    ("row", "version"),
    [
        ({"doc_version": 2, "revision": 9}, 2),
        ({"doc_version": 5, "revision": 3}, 4),
        ({"revision": 1}, 2),
        ({"revision": 8}, 4),
        ({}, 4),
    ],
    ids=("its version", "its revision", "newest at its revision", "no revision copied", "none"),
)
def test_a_carried_row_goes_under_the_copied_version_it_belongs_to(
    row: dict[str, Any], version: int
) -> None:
    heads = [(1, 1), (2, 1), (3, 2), (4, 3)]
    assert cc.carried_version(row, heads) == version


def test_a_row_of_a_document_with_no_copied_head_is_left_out() -> None:
    assert cc.carried_version({"revision": 1}, []) is None


# -- the waits, the run, step 8 and step 9 -------------------------------------------------


def _wait(scope_type: str) -> dict[str, Any]:
    return {
        "source_uri": "doc://a",
        "erasure_id": str(uuid.uuid4()),
        "user_id": "ann" if scope_type == "user_id" else "-",
        "agent": "-",
        "session_id": "-",
        "scope_type": scope_type,
        "hold_ids": [1, 2],
    }


async def test_a_user_erasures_wait_is_carried_per_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    inserted: list[dict[str, Any]] = []
    wait = _wait("user_id")

    async def waiting(_org: str, _namespace: str) -> list[dict[str, Any]]:
        return [wait]

    async def waiting_count(_org: str, _namespace: str) -> int:
        return 2

    async def insert(_c: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
        assert table == "hold_waits"
        inserted.extend(rows)

    monkeypatch.setattr(cutover_store, "waiting", waiting)
    monkeypatch.setattr(cutover_store, "waiting_count", waiting_count)
    monkeypatch.setattr(shard_writes, "insert", insert)
    entry = _row((RUN_MODEL,))
    expected = content_cutover.Expected()
    waits = await content_cutover.user_waits(entry.org, entry.namespace)
    await content_cutover._waits(None, entry, waits, expected)  # type: ignore[arg-type]
    assert [(r["hold"], str(r["erasure"]), r["user_id"]) for r in inserted] == [
        (1, wait["erasure_id"], "ann"),
        (2, wait["erasure_id"], "ann"),
    ]
    assert expected.hold_waits == 2


@pytest.mark.parametrize(
    "scope_type",
    [
        "namespace",
        "namespace_list",
        "speaker",
        "label_reached",
        "speaker_derived",
        "speaker_derived_scrub",
    ],
)
async def test_a_wait_of_another_scope_refuses_the_namespace_before_it_is_placed(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when the copy carries a wait whose step is no user erasure, where a shard's
    release leg would run a user erasure of the row's '-' on the held document and step 9
    would write main's row done; or when the refusal comes after the namespace is placed,
    so every run places and copies it whole only to refuse it again."""

    async def not_done(_org: str, _namespace: str) -> bool:
        return False

    async def waiting(_org: str, _namespace: str) -> list[dict[str, Any]]:
        return [_wait("user_id"), _wait(scope_type)]

    async def place(*_: Any) -> Any:
        raise AssertionError("the namespace was placed")

    monkeypatch.setattr(cutover_store, "done", not_done)
    monkeypatch.setattr(cutover_store, "waiting", waiting)
    monkeypatch.setattr(content_cutover, "_place", place)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover.cutover_namespace("acme", "docs")
    assert str(refused.value).startswith("'acme/docs': erasures waiting on a legal hold")
    assert f"by scope: {{'{scope_type}': 1}}" in str(refused.value)


async def test_a_clickhouse_only_run_sends_no_statement_and_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the runner reads or takes anything under ClickHouse alone, which has no
    content shards and keeps every row where it is."""

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("a ClickHouse-only run touched a store")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(leases, "cluster_lease", refuse)
    monkeypatch.setattr(cutover_store, "record", refuse)
    monkeypatch.setattr(cutover_store, "orgs", refuse)
    report = await content_cutover_run.run()
    assert report == content_cutover_run.Report()


async def test_a_rebuild_reads_nothing_while_another_holds_the_cutover_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rebuild checks or restores without the run's lease: a run in another
    process could verify the same shard's backup and drop main's tables under the copy."""

    @asynccontextmanager
    async def busy(name: str, **_: Any) -> AsyncIterator[None]:
        raise leases.LeaseBusy(name)
        yield

    async def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("a rebuild read without the lease")

    monkeypatch.setattr(leases, "cluster_lease", busy)
    monkeypatch.setattr(cutover_store, "record", refuse)
    with pytest.raises(leases.LeaseBusy):
        await content_cutover_run.rebuild(1)


def _placements(monkeypatch: pytest.MonkeyPatch, answer: Exception | list[Any]) -> None:
    async def writer_client(_shard: int) -> object:
        return object()

    async def every(_c: Any) -> list[Any]:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_placement, "every", every)


@pytest.mark.parametrize(
    "error",
    [
        "Code: 81. DB::Exception: Database cd_x_a does not exist. (UNKNOWN_DATABASE)",
        "Code: 60. DB::Exception: Unknown table expression identifier 'placement'. (UNKNOWN_TABLE)",
    ],
    ids=("database", "table"),
)
async def test_a_shard_whose_tables_are_gone_is_lost(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    _placements(monkeypatch, RuntimeError(error))
    with pytest.raises(content_cutover_run.ShardLost, match="content_cutover_run.rebuild"):
        await content_cutover_run._check_held(1, [_row((RUN_MODEL,))])


async def test_a_shard_whose_database_is_gone_is_lost_when_its_client_connects_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a process that reaches the shard first, as a run at the next boot does,
    answers 'retry shortly' on every attempt: the connect wraps the server's answer, whose
    code only its cause carries."""

    async def writer_client(_shard: int) -> object:
        try:
            raise RuntimeError("Code: 81. DB::Exception: Database cd_x_a does not exist.")
        except RuntimeError as e:
            raise BackendUnavailableError(
                "a content shard's ClickHouse service did not answer"
            ) from e

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    with pytest.raises(content_cutover_run.ShardLost, match="content_cutover_run.rebuild"):
        await content_cutover_run._check_held(1, [_row((RUN_MODEL,))])


async def test_a_shard_that_does_not_connect_otherwise_is_not_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def writer_client(_shard: int) -> object:
        try:
            raise ConnectionRefusedError("connection refused")
        except ConnectionRefusedError as e:
            raise BackendUnavailableError(
                "a content shard's ClickHouse service did not answer"
            ) from e

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    with pytest.raises(BackendUnavailableError):
        await content_cutover_run._check_held(1, [_row((RUN_MODEL,))])


async def test_a_shard_that_holds_no_copy_of_a_namespace_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _placements(monkeypatch, [])
    with pytest.raises(content_cutover_run.ShardLost, match="it holds no copy of"):
        await content_cutover_run._check_held(1, [_row((RUN_MODEL,))])


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), RuntimeError("Code: 159. DB::Exception: (TIMEOUT_EXCEEDED)")],
    ids=("timeout", "server error"),
)
async def test_a_shard_that_fails_otherwise_is_not_lost(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Fails when a transient failure tells the operator to rebuild the shard, which fences
    it and copies everything again: the run is retried instead."""
    _placements(monkeypatch, error)
    with pytest.raises(type(error)):
        await content_cutover_run._check_held(1, [_row((RUN_MODEL,))])


COPIED_AT = "2027-01-01T00:00:00+00:00"


def _cell(
    monkeypatch: pytest.MonkeyPatch,
    *,
    copied: bool,
    backed_up: Mapping[int, str],
    with_heads: Sequence[str] = ("docs",),
    marked: Sequence[str] = ("docs",),
) -> list[str]:
    """A cell whose copy ended for every org at `COPIED_AT` when `copied`, with copies on
    shards 1 and 2, each backup `backed_up` names verified against the copy's end it
    names; main holds document heads of org acme's namespaces `with_heads`, and those
    `marked` verified. What step 9 went on to do."""
    did: list[str] = []

    async def migrated() -> dict[int, list[Entry]]:
        return {1: [], 2: []}

    async def record(name: str, key: str = "") -> str:
        if name == cutover_store.COPIED:
            return COPIED_AT if copied else ""
        assert name == cutover_store.BACKED_UP
        return backed_up.get(int(key), "")

    async def unverified() -> list[tuple[str, str]]:
        return [("acme", ns) for ns in with_heads if ns not in marked]

    async def dropped() -> bool:
        return False

    async def class_tables(_names: Sequence[str]) -> list[str]:
        did.append("class_tables")
        return []

    monkeypatch.setattr(content_cutover_run, "_migrated", migrated)
    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "unverified", unverified)
    monkeypatch.setattr(cutover_store, "heads_dropped", dropped)
    monkeypatch.setattr(cutover_store, "class_tables", class_tables)
    return did


async def test_step_9_refuses_before_the_copy_ended_for_every_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 drops main's tables before a run recorded that every org's
    namespaces verified: an org's only copy may still be on main."""
    did = _cell(monkeypatch, copied=False, backed_up={1: COPIED_AT, 2: COPIED_AT})
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.finish()
    assert str(refused.value) == "the cutover's copy has not ended for every org: run it again"
    assert did == []


async def test_step_9_refuses_while_a_namespace_main_holds_documents_of_did_not_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 trusts the record that the copy ended once main took documents
    into a namespace with no verified copy, or once an org's marks were cleared: the drop
    would lose the namespace's only copy."""
    did = _cell(
        monkeypatch,
        copied=True,
        backed_up={1: COPIED_AT, 2: COPIED_AT},
        with_heads=("docs", "later"),
    )
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.finish()
    assert str(refused.value) == (
        "namespaces with documents on main and no verified copy, 1 in all: 'acme/later'; "
        "run the cutover again"
    )
    assert did == []


@pytest.mark.parametrize(
    "backed_up",
    [{1: COPIED_AT}, {1: COPIED_AT, 2: "2026-12-31T00:00:00+00:00"}],
    ids=("none", "before the copy's last end"),
)
async def test_step_9_refuses_while_a_shard_lacks_a_backup_since_the_copy_ended(
    monkeypatch: pytest.MonkeyPatch, backed_up: Mapping[int, str]
) -> None:
    """Fails when step 9 drops main's tables while a shard holds the only copy of what it
    copied, the copied rows having gone through no batch, or counts a backup verified
    before a run copied again."""
    did = _cell(monkeypatch, copied=True, backed_up=backed_up)
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.finish()
    assert str(refused.value) == "content shards with no verified backup: 2"
    assert did == []


async def test_step_9_passes_its_checks_once_every_namespace_verified_and_backed_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 refuses once the copy ended, no namespace is owed a copy and every
    shard's backup verified against the copy's last end: it would never drop."""
    did = _cell(monkeypatch, copied=True, backed_up={1: COPIED_AT, 2: COPIED_AT})

    async def stop(_names: Sequence[str]) -> list[str]:
        did.append("class_tables")
        raise RuntimeError("past the checks")

    monkeypatch.setattr(cutover_store, "class_tables", stop)
    with pytest.raises(RuntimeError, match="past the checks"):
        await content_cutover_run.finish()
    assert did == ["class_tables"]


def _backups_of(
    monkeypatch: pytest.MonkeyPatch, recorded: Mapping[int, str], held: list[bool]
) -> list[str]:
    """Shards 1 and 2 holding copies, whose backups `recorded` verified against the copy's
    end it names, each a service's backup found done at once; each check of shard 1's
    copies answers the next of `held` (gone for False), shard 2's always held. What step 8
    did, in order."""
    did: list[str] = []
    copies = [_row((RUN_MODEL,))]

    async def migrated() -> dict[int, list[Entry]]:
        return {1: copies, 2: copies}

    async def registry() -> Any:
        shard = SimpleNamespace(warehouse="w")
        warehouses = {"w": SimpleNamespace(cloud_service="svc")}
        return SimpleNamespace(shards={1: shard, 2: shard}, warehouses=warehouses)

    async def restores() -> Any:
        return SimpleNamespace(ended={})

    async def record(name: str, key: str = "") -> str:
        assert name == cutover_store.BACKED_UP
        return recorded.get(int(key), "")

    async def set_record(name: str, position: str, key: str = "") -> None:
        did.append(f"recorded {key} at {position}")

    async def check_held(shard_id: int, _entries: Sequence[Entry]) -> None:
        did.append(f"checked {shard_id}")
        if shard_id == 1 and not held.pop(0):
            raise content_cutover_run.ShardLost("gone")

    async def cloud_backup(_service: str, shard_id: int, _since: datetime) -> None:
        did.append(f"backup {shard_id}")

    monkeypatch.setattr(content_cutover_run, "_migrated", migrated)
    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_restores, "restores", restores)
    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "set_record", set_record)
    monkeypatch.setattr(content_cutover_run, "_check_held", check_held)
    monkeypatch.setattr(content_cutover_run, "_cloud_backup", cloud_backup)
    return did


async def test_a_shard_that_loses_its_copies_during_its_backup_is_not_recorded_backed_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 8 checks the shard's copies only before it waits: a service backup
    taken after the shard lost them completes and starts after the copy, and step 9 would
    drop main's tables while the copies are nowhere."""
    did = _backups_of(monkeypatch, {}, held=[True, False])
    with pytest.raises(content_cutover_run.ShardLost):
        await content_cutover_run.back_up_all(datetime.fromisoformat(COPIED_AT))
    assert did == ["checked 1", "backup 1", "checked 1"]


async def test_step_8_backs_up_again_each_shard_backed_up_before_the_copy_last_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a backup verified before a run copied again counts: the shard's new
    copies would be in no backup when step 9 drops main's tables."""
    did = _backups_of(
        monkeypatch, {1: COPIED_AT, 2: "2026-12-31T00:00:00+00:00"}, held=[True, True]
    )
    assert await content_cutover_run.back_up_all(datetime.fromisoformat(COPIED_AT)) == [2]
    assert did == ["checked 2", "backup 2", "checked 2", f"recorded 2 at {COPIED_AT}"]


def _copies(
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    last: str,
    owed: list[tuple[str, str]],
    refused: Sequence[str] = (),
    placed: Mapping[str, bool] | None = None,
) -> list[str]:
    """A cell whose copy first ended at `first` and last ended at `last` ('' for never),
    with org acme; main holds documents of the namespaces `owed` names with no verified
    copy, and the copy of those `refused` names does not verify. Those `placed` names have
    a directory row, whose batch log holds rows since an hour before the first end where it
    maps to True; the others have none. What the run did."""
    did: list[str] = []
    named = list(placed or {})

    async def record(name: str, key: str = "") -> str:
        return {cutover_store.FIRST_COPIED: first, cutover_store.COPIED: last}[name]

    async def org_entries(org: str, namespaces: Sequence[str]) -> list[Entry]:
        [ns] = namespaces
        if ns not in named:
            return []
        return [replace(_row(("m",)), org=org, namespace=ns, ns_id=named.index(ns))]

    async def written_since(_client: Any, _org_id: int, ns_id: int, at: datetime) -> bool:
        assert placed and at == datetime.fromisoformat(first) - content_restore.LOG_MARGIN
        did.append(f"read the batch log of {named[ns_id]}")
        return placed[named[ns_id]]

    async def unverified() -> list[tuple[str, str]]:
        return owed

    async def orgs() -> list[str]:
        return ["acme"]

    async def cutover_org(org: str) -> list[str]:
        did.append(f"copied {org}")
        return [ns for _, ns in owed]

    async def cutover_namespace(org: str, namespace: str) -> bool:
        did.append(f"copied {org}/{namespace}")
        if namespace in refused:
            raise content_cutover.CutoverMismatch(f"'{org}/{namespace}': refused")
        return True

    async def set_record(name: str, position: str, key: str = "") -> None:
        kind = {cutover_store.FIRST_COPIED: "first", cutover_store.COPIED: "last"}[name]
        did.append(f"recorded the {kind} end" if position else f"cleared the {kind} end")

    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "unverified", unverified)
    monkeypatch.setattr(cutover_store, "orgs", orgs)
    monkeypatch.setattr(cutover_store, "set_record", set_record)
    monkeypatch.setattr(content_cutover, "cutover_org", cutover_org)
    monkeypatch.setattr(content_cutover, "cutover_namespace", cutover_namespace)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(batch_logs, "written_since", written_since)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    return did


async def test_the_first_copy_takes_every_org_and_records_its_first_end_before_its_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first copy records its last end alone, or before its first: a run
    stopped between them would copy every org's namespaces again, those the deployment made
    on their shards since included."""
    did = _copies(monkeypatch, "", "", [("acme", "docs")])
    report = content_cutover_run.Report()
    await content_cutover_run._copy_all(report)
    assert did == ["copied acme", "recorded the first end", "recorded the last end"]
    assert report.copied == [quoted_scope("acme", "docs")]


async def test_a_run_after_the_copy_ended_copies_nothing_while_every_namespace_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did = _copies(monkeypatch, COPIED_AT, COPIED_AT, [])
    report = content_cutover_run.Report()
    assert await content_cutover_run._copy_all(report) == datetime.fromisoformat(COPIED_AT)
    assert did == [] and report.copied == []


async def test_a_run_after_the_copy_ended_copies_only_the_namespaces_main_holds_documents_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run skips the copy once its end is recorded, though main took documents
    into a namespace since, or copies each org whole: a namespace the deployment made since
    on its shard alone would be copied again from the start, its rows deleted. The last end
    is cleared before the copy, so a run stopped before it records the new one leaves step 9
    refused."""
    did = _copies(monkeypatch, COPIED_AT, COPIED_AT, [("acme", "later")])
    report = content_cutover_run.Report()
    copied_at = await content_cutover_run._copy_all(report)
    assert copied_at > datetime.fromisoformat(COPIED_AT)
    assert did == ["cleared the last end", "copied acme/later", "recorded the last end"]
    assert report.copied == [quoted_scope("acme", "later")]


async def test_a_run_after_a_copy_again_stopped_before_its_end_records_a_new_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run that finds the last end cleared and nothing owed returns an earlier
    end: step 8 would skip every shard whose backup verified against it, and step 9 would
    drop main's tables with the namespaces copied again in no backup."""
    did = _copies(monkeypatch, COPIED_AT, "", [])
    copied_at = await content_cutover_run._copy_all(content_cutover_run.Report())
    assert copied_at > datetime.fromisoformat(COPIED_AT)
    assert did == ["recorded the last end"]


async def test_a_copy_again_refused_records_no_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a namespace refused stops the others or lets the run record an end: step 9
    would drop main's tables with that namespace's only copy on main."""
    owed = [("acme", "bad"), ("acme", "later")]
    did = _copies(monkeypatch, COPIED_AT, COPIED_AT, owed, refused=("bad",))
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover_run._copy_all(content_cutover_run.Report())
    assert str(refused.value) == (
        "namespaces that did not verify, 1 in all, each refusal logged: 'acme/bad'"
    )
    assert did == ["cleared the last end", "copied acme/bad", "copied acme/later"]


def _hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


async def test_a_copy_again_refuses_a_namespace_its_shard_took_writes_into(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a run copies again a namespace with a directory row whose batch log holds
    writes since the copy first ended, or lets it stop the others: the copy deletes the
    namespace's shard rows first, so the writes the deployment served there would be lost.
    One placed with no such write, such as one whose copy again stopped, is copied."""
    caplog.set_level(logging.WARNING)
    first = _hours_ago(24)
    owed = [("acme", "served"), ("acme", "stopped"), ("acme", "later")]
    placed = {"served": True, "stopped": False}
    did = _copies(monkeypatch, first, COPIED_AT, owed, placed=placed)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover_run._copy_all(content_cutover_run.Report())
    assert str(refused.value) == (
        "namespaces that did not verify, 1 in all, each refusal logged: 'acme/served'"
    )
    assert did == [
        "cleared the last end",
        "read the batch log of served",
        "read the batch log of stopped",
        "copied acme/stopped",
        "copied acme/later",
    ]
    [logged] = [r.getMessage() for r in caplog.records if r.name == content_cutover_run.__name__]
    assert logged.startswith("content cutover: 'acme/served' is not copied again: ")
    assert logged.endswith(
        "(its batch log holds writes since); once its shard holds what it should, record it "
        "verified (`knowledge.store.content_cutover.set_done`)"
    )


@pytest.mark.parametrize(
    ("hours", "read"),
    [(BATCH_LOG_DAYS * 24 - 2, True), (BATCH_LOG_DAYS * 24 - 1, False)],
    ids=("within the logs", "past the logs"),
)
async def test_a_copy_again_refuses_a_placed_namespace_once_the_batch_logs_lost_rows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, hours: int, read: bool
) -> None:
    """Fails when a run copies again a namespace with a directory row once the batch logs,
    read from an hour before the first end, no longer hold every row since: a write older
    than they keep would not show, and the copy would delete it."""
    caplog.set_level(logging.WARNING)
    owed = [("acme", "stopped")]
    did = _copies(monkeypatch, _hours_ago(hours), "", owed, placed={"stopped": False})
    if read:
        await content_cutover_run._copy_all(content_cutover_run.Report())
        assert did == [
            "read the batch log of stopped",
            "copied acme/stopped",
            "recorded the last end",
        ]
        return
    with pytest.raises(content_cutover.CutoverMismatch, match="'acme/stopped'"):
        await content_cutover_run._copy_all(content_cutover_run.Report())
    assert did == []
    [logged] = [r.getMessage() for r in caplog.records if r.name == content_cutover_run.__name__]
    assert "(the batch logs no longer reach back to it)" in logged


def _rebuilt(monkeypatch: pytest.MonkeyPatch, first: str, last: str) -> list[datetime]:
    """A cell whose copy first ended at `first` and last ended at `last`, no shard's backup
    verified and main's tables kept, where a rebuild takes the lease at once: the bases the
    rebuild's restores start from."""
    bases: list[datetime] = []

    async def record(name: str, key: str = "") -> str:
        return {cutover_store.FIRST_COPIED: first, cutover_store.COPIED: last}.get(name, "")

    async def dropped() -> bool:
        return False

    @asynccontextmanager
    async def lease(_name: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def restore_shard(_shard_id: int, _warehouse: str, *, database: str, base: Any) -> Any:
        bases.append(base.started_at)

    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "heads_dropped", dropped)
    monkeypatch.setattr(content_restore, "restore_shard", restore_shard)
    return bases


@pytest.mark.parametrize("last", [COPIED_AT, ""], ids=("copied", "copying again"))
async def test_a_rebuild_replays_from_the_copys_first_end(
    monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    """Fails when a rebuild replays the batch logs from the copy's last end, or is refused
    while a run copies again: the writes the deployment made on the shard between the two
    ends would be lost, or a copy again stopped on the lost shard could never end."""
    first = _hours_ago(24)
    bases = _rebuilt(monkeypatch, first, last)
    await content_cutover_run.rebuild(1)
    assert bases == [datetime.fromisoformat(first)]


async def test_a_rebuild_refuses_once_the_batch_logs_no_longer_reach_the_first_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rebuild replays batch logs that no longer hold every row since an hour
    before the copy first ended: the writes older than they keep, which a backup of the
    shard may hold, would be left out without a word."""
    bases = _rebuilt(monkeypatch, _hours_ago(BATCH_LOG_DAYS * 24 - 1), COPIED_AT)
    with pytest.raises(content_cutover_run.CutoverRefused, match="content_restore.restore_shard"):
        await content_cutover_run.rebuild(1)
    assert bases == []
