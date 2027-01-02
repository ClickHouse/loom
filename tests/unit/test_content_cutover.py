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
without its tables or copies, whether it connects or queries first, the copy alone under the
run's lease and the guard's `migrating()`, waiting for another process until it records the
end or lets the lease go, the copy's end recorded once and final, a run taking steps 8 and 9
after the copy, a run after the end backing up and leaving step 9 refused on a namespace a
document head or a sync member of main names with no verified copy, a rebuild's replay from
the copy's end, its refusal a day before the batch logs may drop the rows it replays, and a
stopped rebuild going on while they hold what it replays, step 8's check of the copies after
each backup, and step 9's refusals."""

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
from server.knowledge.app import (
    content_cutover,
    content_cutover_run,
    content_holds,
    content_restore,
)
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_postings, segments
from server.knowledge.domain.content_holds import ShardHolds
from server.knowledge.domain.content_seal import (
    DIRECT,
    HoldKey,
    SourceKey,
    SpeakerKey,
    doc_address,
    lookup_key_hmacs,
)
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan, passage_sha256
from server.knowledge.domain.sources import mirror_uri, source_id_tag, source_tag
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import (
    content_restores,
    hold_keys,
    shard_holds,
    shard_writes,
    source_keys,
)
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 3, 4, 5, 6, 7)
KEY = doc_address("doc://a")
SPEAKER = SpeakerKey(bytes(range(32)))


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
           "hidden_passage": "", "keys": []}  # fmt: skip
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


def test_the_copy_keeps_mains_chunk_keys_on_their_segments_and_their_hmacs_on_chunk_terms() -> None:
    """Fails when the copy drops the keys main's chunk row holds (`loom.chunks.keys`): each
    segment keeps its chunk's keys, cut from main's text or rebuilt from its chunks, and a
    live version's `chunk_terms` rows keep their keyed HMACs, never the keys."""
    row = {"chunk_idx": 0, "content": "x", "context": "", "hidden": 0, "hidden_reason": "",
           "hidden_passage": "", "chunk_metadata": "{}", "keys": ["sql:orders"]}  # fmt: skip
    assert cutover_store._chunk(row).keys == ("sql:orders",)
    text = "SELECT id FROM orders;\nplain words\n"
    chunks = _chunks(text)
    chunks[0] = replace(chunks[0], keys=("sql:orders",))
    for found in (cc.version_segments(chunks, text), cc.version_segments(chunks)):
        assert [s.keys for s in found] == [("sql:orders",), ()]
    out = content_cutover._Page(_row((RUN_MODEL,)), RUN_MODEL, 1024, SPEAKER)
    content_cutover._index(out, KEY, 5, cc.version_segments(chunks, text), ["", ""], 3)
    assert [(r["chunk"], r["keys"]) for r in out.rows["chunk_terms"]] == [
        (0, lookup_key_hmacs(SPEAKER, ["sql:orders"])),
        (1, []),
    ]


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
    out = content_cutover._Page(_row((RUN_MODEL,)), RUN_MODEL, 1024, SPEAKER)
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
    ident = {"org_id": out.entry.org_id, "ns_id": out.entry.ns_id, "doc_key": KEY}
    version = {**ident, "content_version": 5}
    assert out.rows["chunk_terms"] == cb.chunk_terms(version, words, found, SPEAKER)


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

    async def carry_org(org: str) -> None:
        tried.append(f"carry {org}")

    monkeypatch.setattr(cutover_store, "namespaces", registered_namespaces)
    monkeypatch.setattr(pg_cursors, "namespaces", synced_namespaces)
    monkeypatch.setattr(content_cutover, "cutover_namespace", cutover_namespace)
    monkeypatch.setattr(content_cutover, "_carry_org", carry_org)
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


async def test_an_orgs_org_keyed_tables_are_carried_once_every_namespace_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the org-keyed tables are carried before the org's last namespace verified,
    which leaves a namespace copied later without its rows, or while one is refused, whose
    copy starts again from nothing at the next run."""
    tried = _org(monkeypatch, {})
    assert await content_cutover.cutover_org("acme") == ["a", "b", "c"]
    assert tried == ["a", "b", "c", "carry acme"]
    refused = _org(monkeypatch, {"b": content_cutover.CutoverMismatch("'acme/b': x")})
    with pytest.raises(content_cutover.CutoverMismatch):
        await content_cutover.cutover_org("acme")
    assert refused == ["a", "b", "c"]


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

    async def none_headless(_org: str, _namespace: str) -> int:
        return 0

    monkeypatch.setattr(cutover_store, "done", not_done)
    monkeypatch.setattr(cutover_store, "waiting", no_waits)
    monkeypatch.setattr(content_cutover, "adopt_headless", none_headless)
    monkeypatch.setattr(content_cutover, "_place", made_before)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_restores, "delete_pairs", delete_pairs)
    caplog.set_level(logging.INFO, logger=content_cutover.__name__)
    with pytest.raises(Stop):
        await content_cutover.cutover_namespace("acme", namespace)
    assert _logged(caplog) == [
        "content cutover: copying 'acme/it\\x27s\\nteam' again from the start"
    ]


async def test_a_copy_whose_org_has_no_speaker_key_is_refused_before_it_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org with no speaker key ends the cutover run, or lets the copy start:
    the namespace is refused as a mismatch, which `cutover_org` logs before it tries the
    rest, whichever table would first need the key."""

    @asynccontextmanager
    async def connection() -> AsyncIterator[object]:
        yield object()

    async def no_speaker_key(_conn: object, org: str) -> None:
        assert org == "acme"

    async def copy(*_: Any) -> None:
        raise AssertionError("the copy started")

    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(source_keys, "speaker_key", no_speaker_key)
    monkeypatch.setattr(content_cutover, "_copy_documents", copy)
    shard: Any = object()
    with pytest.raises(content_cutover.CutoverMismatch, match="its org has no speaker key"):
        await content_cutover.copy_namespace(shard, _row(()), 3, [])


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


def _cell_sort_key(table: str) -> list[str]:
    """The columns of a cell table's sort key in schemas/schema.sql."""
    text = (ROOT / "schemas/schema.sql").read_text()
    block = re.search(rf"CREATE TABLE IF NOT EXISTS loom\.{table}\n\(.*?;\n", text, re.S)
    assert block is not None, table
    order = re.search(r"\nORDER BY \(([^)]*)\)", block[0])
    assert order is not None, table
    return [c.strip() for c in order[1].split(",")]


def test_the_org_keyed_tables_are_those_whose_key_puts_columns_before_namespace() -> None:
    """Fails when a carried table whose sort key puts a column between `org` and
    `namespace` is read a namespace at a time, where each namespace's read reads the org's
    rows, or when one keyed by namespace waits for the org's pass."""
    keys = {t: _cell_sort_key(t) for t in content_cutover.CARRIED_TABLES}
    assert {k[0] for k in keys.values()} == {"org"}
    org_keyed = {t for t, k in keys.items() if k[1] != "namespace"}
    assert set(content_cutover.ORG_KEYED) == org_keyed
    assert set(content_cutover.NAMESPACE_KEYED) == set(keys) - org_keyed


async def test_an_org_pass_skips_a_done_table_and_deletes_what_a_stopped_one_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rerun copies an org-keyed table again over the rows a stopped pass
    wrote, which its verify then finds twice, or copies a table whose pass verified: the
    anchors' pass verified, the link targets' stopped, the mark events' not started."""
    entry = _row((RUN_MODEL,))
    marks = {"document_anchors": pg_cursors.DONE, "document_link_targets": cutover_store.COPYING}
    calls: list[tuple[Any, ...]] = []

    async def record(name: str, key: str = "", *, org: str = "") -> str:
        assert (name, org) == (cutover_store.ORG_TABLES, "acme")
        return marks.get(key, "")

    async def set_record(name: str, position: str, key: str = "", *, org: str = "") -> None:
        assert (name, org) == (cutover_store.ORG_TABLES, "acme")
        calls.append(("mark", key, position))

    async def verified_entries(_org: str) -> list[Entry]:
        return [entry]

    async def cell_tables(names: Sequence[str]) -> dict[str, cutover_store.CellTable]:
        return {n: cutover_store.CellTable(n, True, ()) for n in names}

    async def hmacs(_org: str) -> Any:
        return _hmacs

    async def delete_carried(table: str, entries: Any) -> None:
        calls.append(("delete", table, [e.namespace for e in entries]))

    async def carry(_org: str, table: cutover_store.CellTable, *_: Any) -> int:
        calls.append(("carry", table.name))
        return 0

    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "set_record", set_record)
    monkeypatch.setattr(cutover_store, "cell_tables", cell_tables)
    monkeypatch.setattr(content_cutover, "verified_entries", verified_entries)
    monkeypatch.setattr(content_cutover, "_org_hmacs", hmacs)
    monkeypatch.setattr(content_cutover, "_delete_carried", delete_carried)
    monkeypatch.setattr(content_cutover, "_carry_org_table", carry)
    await content_cutover._carry_org("acme")
    assert calls == [
        ("delete", "document_link_targets", [entry.namespace]),
        ("carry", "document_link_targets"),
        ("mark", "document_link_targets", pg_cursors.DONE),
        ("mark", "document_mark_events", cutover_store.COPYING),
        ("carry", "document_mark_events"),
        ("mark", "document_mark_events", pg_cursors.DONE),
    ]


async def test_an_org_pass_whose_org_has_no_speaker_key_is_refused_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the org pass marks a table copying, or writes to a shard, for an org with
    no speaker key, whose turns' and facets' HMACs it cannot make."""

    @asynccontextmanager
    async def connection() -> AsyncIterator[object]:
        yield object()

    async def no_speaker_key(_conn: object, org: str) -> None:
        assert org == "acme"

    async def verified_entries(_org: str) -> list[Entry]:
        return [_row((RUN_MODEL,))]

    async def cell_tables(names: Sequence[str]) -> dict[str, cutover_store.CellTable]:
        return {n: cutover_store.CellTable(n, True, ()) for n in names}

    async def marked(*_: Any, **__: Any) -> str:
        raise AssertionError("a table's pass started")

    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(source_keys, "speaker_key", no_speaker_key)
    monkeypatch.setattr(content_cutover, "verified_entries", verified_entries)
    monkeypatch.setattr(cutover_store, "cell_tables", cell_tables)
    monkeypatch.setattr(cutover_store, "record", marked)
    with pytest.raises(content_cutover.CutoverMismatch, match="has no speaker key"):
        await content_cutover._carry_org("acme")


def _placed_on(ns_id: int, namespace: str, shard: int) -> Entry:
    return Entry(
        "acme",
        namespace,
        org_id=7,
        ns_id=ns_id,
        shards=content_directory.one_entry(shard, 1),
        state="active",
        generation=1,
        writer_buckets=1,
        models=(RUN_MODEL,),
    )


class _OrgPass:
    """The fakes of an org pass over `document_mark_events` of the org `acme`: `pages` as
    main's rows in key order, `main` as main's count of each namespace's rows, and two
    shards that keep each insert and count what they hold. A row of the document
    `doc://headless` has no copied head."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        pages: list[list[dict[str, Any]]],
        main: dict[str, int],
    ) -> None:
        self.inserted: list[tuple[str, list[tuple[int, bytes]]]] = []
        self.on_shard: dict[str, dict[int, int]] = {"shard3": {}, "shard4": {}}

        async def rows_page(org: str, namespace: str | None, *_: Any) -> list[dict[str, Any]]:
            assert (org, namespace) == ("acme", None)
            return pages.pop(0) if pages else []

        async def org_row_counts(org: str, table: cutover_store.CellTable) -> dict[str, int]:
            assert (org, table.name) == ("acme", "document_mark_events")
            return main

        async def writer_client(shard: int) -> str:
            return f"shard{shard}"

        async def org_version_keys(
            client: str, org_id: int, keys: Any
        ) -> dict[tuple[int, bytes], list[cutover_store.VersionKey]]:
            assert org_id == 7
            version = cutover_store.VersionKey(1, 1, uuid.UUID(int=1), 0, b"w")
            return {k: [version] for k in keys if k[1] != doc_address("doc://headless")}

        async def insert(client: str, table: str, rows: list[dict[str, Any]]) -> None:
            assert table == "document_mark_events"
            self.inserted.append((client, sorted((r["ns_id"], r["doc_key"]) for r in rows)))
            for r in rows:
                counts = self.on_shard[client]
                counts[r["ns_id"]] = counts.get(r["ns_id"], 0) + 1

        async def namespace_counts(
            client: str, _org_id: int, _t: str, ns_ids: Any
        ) -> dict[int, int]:
            return {n: self.on_shard[client][n] for n in ns_ids if n in self.on_shard[client]}

        monkeypatch.setattr(cutover_store, "rows_page", rows_page)
        monkeypatch.setattr(cutover_store, "org_row_counts", org_row_counts)
        monkeypatch.setattr(cutover_store, "org_version_keys", org_version_keys)
        monkeypatch.setattr(cutover_store, "namespace_counts", namespace_counts)
        monkeypatch.setattr(content_directory, "writer_client", writer_client)
        monkeypatch.setattr(shard_writes, "insert", insert)


async def test_an_org_pass_sends_each_page_to_its_namespaces_shards_one_insert_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the org's pass inserts a page's rows a namespace at a time, thousands of
    small parts a page for an org of thousands of namespaces, sends a row to another
    namespace's shard, or carries a row of a namespace it did not place: two pages whose
    rows interleave three placed namespaces on two shards and one not placed, the second
    holding rows of two namespaces of one shard, and a row of a document with no copied
    head, which the verify leaves out."""
    a, b, c = _placed_on(1, "a", 3), _placed_on(2, "b", 4), _placed_on(3, "c", 3)
    placed = {e.namespace: e for e in (a, b, c)}
    pages = [
        [{"namespace": "a", "source_uri": "doc://a1"}, {"namespace": "b", "source_uri": "doc://b"}],
        [
            {"namespace": "stray", "source_uri": "doc://s"},
            {"namespace": "c", "source_uri": "doc://c"},
            {"namespace": "a", "source_uri": "doc://a2"},
            {"namespace": "a", "source_uri": "doc://headless"},
        ],
    ]
    shards = _OrgPass(monkeypatch, pages, {"a": 3, "b": 1, "c": 1, "stray": 1})
    # The second page runs past its limit on rows that tie its last one's key.
    monkeypatch.setattr(settings, "content_cutover_page_members", 2)
    table = cutover_store.CellTable("document_mark_events", False, ())
    assert await content_cutover._carry_org_table("acme", table, placed, _hmacs) == 1
    assert shards.inserted == [
        ("shard3", [(1, doc_address("doc://a1"))]),
        ("shard4", [(2, doc_address("doc://b"))]),
        ("shard3", sorted([(1, doc_address("doc://a2")), (3, doc_address("doc://c"))])),
    ]
    assert shards.on_shard == {"shard3": {1: 2, 3: 1}, "shard4": {2: 1}}


async def test_an_org_pass_refuses_a_namespace_whose_pages_skipped_a_row_of_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the org pass's verify expects the rows its own pages gave: pages that
    skip a row of main, at a page's edge or past a key the cursor compares out of order,
    would verify, and step 9 would then drop the row with main's table."""
    a, b = _placed_on(1, "a", 3), _placed_on(2, "b", 4)
    pages = [
        [{"namespace": "a", "source_uri": "doc://a1"}, {"namespace": "b", "source_uri": "doc://b"}]
    ]
    _OrgPass(monkeypatch, pages, {"a": 2, "b": 1})
    table = cutover_store.CellTable("document_mark_events", False, ())
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover._carry_org_table("acme", table, {"a": a, "b": b}, _hmacs)
    assert str(refused.value) == (
        "namespaces whose rows of document_mark_events did not verify, 1 in all: 'acme/a'"
    )


async def test_an_org_pass_names_each_namespace_whose_rows_did_not_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose shard holds other rows of an org-keyed table than the
    pass gave it verifies, or the refusal does not name it."""
    a, b = _placed_on(1, "a", 3), _placed_on(2, "b", 3)

    async def writer_client(shard: int) -> str:
        return f"shard{shard}"

    async def namespace_counts(_c: str, _org_id: int, _t: str, _ns: Any) -> dict[int, int]:
        return {1: 2, 2: 1}

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(cutover_store, "namespace_counts", namespace_counts)
    clients = await content_cutover._clients([a, b])
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover._verify_org_table(
            "document_anchors", {"a": a, "b": b}, clients, {"a": 1, "b": 1}
        )
    assert str(refused.value) == (
        "namespaces whose rows of document_anchors did not verify, 1 in all: 'acme/a'"
    )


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


# -- the holds, the waits, the run, step 8 and step 9 --------------------------------------


async def test_the_copy_makes_the_keys_of_a_held_namespaces_holds_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a step after `_holds` makes the holds' keys again, each make a transaction
    under the org's content key lock, or when a kept source key is wrapped before its
    hold's key is made, where the wrap writes nothing. Hold 1 keeps a source key, hold 2 a
    document, and hold 3 names nothing on the namespace, as a document-only hold does in a
    mirror: the originals need its key too, so the one make is of every active hold, with
    the wraps in its transaction, before the read of what lacks a `held_keys` row."""
    calls: list[tuple[Any, ...]] = []
    source = uuid.UUID(int=1)
    made: set[int] = set()
    wrapped: list[tuple[int, uuid.UUID, int]] = []
    holds = content_holds.Holds(
        "team", (1, 2, 3), ShardHolds(tags=(("source:s", 1),), docs=((b"a" * 16, 2),))
    )

    @asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        calls.append(("begin",))
        yield "conn"
        calls.append(("end",))

    @asynccontextmanager
    async def conn() -> AsyncIterator[str]:
        yield "conn"

    async def read(_entry: Entry) -> content_holds.Holds:
        return holds

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def lacking(*_a: Any) -> list[Any]:
        calls.append(("lacking",))
        return []

    async def source_keys_read(*_a: Any) -> list[tuple[uuid.UUID, int, int]]:
        calls.append(("source_keys",))
        return [(source, 1, 1)]

    async def insert(*_a: Any) -> None:
        return None

    async def make(_conn: Any, org: str, refs: Any) -> None:
        calls.append(("make", sorted(refs)))
        made.update(n for _, n in refs)

    # A wrap and an unwrap join their hold's key, as `_REWRAP` and `_UNWRAPPED` do.
    async def rewrap(_conn: Any, org: str, kept: Any) -> int:
        calls.append(("rewrap", sorted(kept)))
        for _, hold, _, source_id, key_no in kept:
            if hold in made:
                wrapped.append((hold, source_id, key_no))
        return len(wrapped)

    async def unwrapped(_conn: Any, org: str, owner: str, numbers: Any) -> dict[int, HoldKey]:
        return {n: HoldKey(bytes(32)) for n in numbers if n in made}

    async def kept_keys(*_a: Any) -> list[tuple[int, uuid.UUID, int]]:
        return wrapped

    async def writer_keys(_conn: Any, org: str, addresses: Any, **_kw: Any) -> dict[Any, Any]:
        calls.append(("writer_keys",))
        return {a: (0, SourceKey(bytes(32))) for a in addresses}

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "connection", conn)
    monkeypatch.setattr(content_holds, "read", read)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(shard_holds, "lacking", lacking)
    monkeypatch.setattr(shard_holds, "source_keys", source_keys_read)
    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(hold_keys, "make", make)
    monkeypatch.setattr(hold_keys, "rewrap", rewrap)
    monkeypatch.setattr(hold_keys, "unwrapped", unwrapped)
    monkeypatch.setattr(hold_keys, "kept_keys", kept_keys)
    monkeypatch.setattr(source_keys, "writer_keys", writer_keys)
    entry = _row((RUN_MODEL,))
    # In `copy_namespace`'s order.
    read_holds = await content_cutover._holds(None, entry)  # type: ignore[arg-type]
    _, held = await content_cutover._original_keys(entry, read_holds)
    await content_cutover._verify_holds(entry, read_holds)
    assert calls == [
        ("source_keys",),
        ("begin",),
        ("make", [("team", 1), ("team", 2), ("team", 3)]),
        ("rewrap", [("team", 1, entry.namespace, source, 1)]),
        ("end",),
        ("lacking",),
        ("begin",),
        ("writer_keys",),
        ("end",),
        ("lacking",),
        ("source_keys",),
    ]
    assert wrapped == [(1, source, 1)]
    assert [n for n, _ in held] == [1, 2, 3]


def _wait(scope_type: str, **row: Any) -> dict[str, Any]:
    return {
        "source_uri": "doc://a",
        "erasure_id": str(uuid.uuid4()),
        "user_id": "ann" if scope_type == "user_id" else "-",
        "agent": "-",
        "session_id": "-",
        "scope_type": scope_type,
        "hold_ids": [1, 2],
        "decision_keys": [],
        **row,
    }


@pytest.mark.parametrize(
    ("wait", "versions"),
    [
        (_wait("user_id"), []),
        # A namespace's decision keys name the decisions a purge confirms, no version: its
        # wait takes every version the copy wrote of the document.
        (_wait("namespace", decision_keys=["decision:d1"]), [4, 9]),
        (_wait("namespace_list"), [4, 9]),
        (_wait("label_reached", decision_keys=["version:12", "version:3", "version:12"]), [3, 12]),
    ],
)
async def test_a_wait_is_carried_per_hold_with_its_scope_and_versions(
    monkeypatch: pytest.MonkeyPatch, wait: dict[str, Any], versions: list[int]
) -> None:
    """Fails when the copy carries a wait without its scope, so the shard runs a user
    erasure of '-' for a namespace's or a label reach's; a label reach's without the
    versions its row names; a namespace's or a list's without the versions the copy wrote of
    the document, or by its address alone, so its release would end versions written on the
    shard after the copy; or when the verify counts the waits without their scope."""
    inserted: list[dict[str, Any]] = []
    read: list[bytes] = []

    async def waiting(_org: str, _namespace: str) -> list[dict[str, Any]]:
        return [wait]

    async def waiting_counts(_org: str, _namespace: str) -> dict[str, int]:
        return {wait["scope_type"]: 2}

    async def org_version_keys(
        _c: Any, _org_id: int, keys: Sequence[tuple[int, bytes]]
    ) -> dict[tuple[int, bytes], list[cutover_store.VersionKey]]:
        read.extend(doc_key for _, doc_key in keys)
        return {k: [_copied_version(v) for v in (9, 4)] for k in keys}

    async def insert(_c: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
        assert table == "hold_waits"
        inserted.extend(rows)

    monkeypatch.setattr(cutover_store, "waiting", waiting)
    monkeypatch.setattr(cutover_store, "waiting_counts", waiting_counts)
    monkeypatch.setattr(cutover_store, "org_version_keys", org_version_keys)
    monkeypatch.setattr(shard_writes, "insert", insert)
    entry = _row((RUN_MODEL,))
    expected = content_cutover.Expected()
    waits = await content_cutover.carried_waits(entry.org, entry.namespace)
    await content_cutover._waits(None, entry, waits, expected)  # type: ignore[arg-type]
    carried = [
        (r["hold"], str(r["erasure"]), r["user_id"], r["scope_type"], r["versions"], r["done"])
        for r in inserted
    ]
    assert carried == [
        (hold, wait["erasure_id"], wait["user_id"], wait["scope_type"], versions, 0)
        for hold in (1, 2)
    ]
    # Only a namespace's or a list's wait takes the versions the copy wrote: a user's step
    # reads the heads at the release, and a label reach's row names its versions.
    whole = wait["scope_type"] in ("namespace", "namespace_list")
    assert read == ([KEY] if whole else [])
    assert expected.hold_waits == {wait["scope_type"]: 2}


def _copied_version(version: int) -> cutover_store.VersionKey:
    return cutover_store.VersionKey(version, 1, uuid.UUID(int=0), 0, b"")


async def test_the_waits_are_carried_a_page_of_documents_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copy reads the copied versions of every waited document at once, so a
    namespace erasure under a namespace-wide hold, which waits on every document of the
    namespace, holds them all in memory; or when a page's rows take another page's
    versions."""
    uris = {doc_address(u): u for u in ("doc://a", "doc://b", "doc://c")}
    keys = sorted(uris)
    versions = {k: [_copied_version(n + 1)] for n, k in enumerate(keys)}
    waiting = [_wait("namespace", source_uri=uris[k]) for k in keys]
    # A second erasure waits on the first document: its rows go in with that document's page.
    waiting.append(_wait("namespace_list", source_uri=uris[keys[0]]))
    reads: list[list[bytes]] = []
    inserts: list[list[tuple[bytes, str, list[int]]]] = []

    async def org_version_keys(
        _c: Any, _org_id: int, wanted: Sequence[tuple[int, bytes]]
    ) -> dict[tuple[int, bytes], list[cutover_store.VersionKey]]:
        reads.append([doc_key for _, doc_key in wanted])
        return {(ns_id, doc_key): versions[doc_key] for ns_id, doc_key in wanted}

    async def insert(_c: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
        assert table == "hold_waits"
        inserts.append(sorted((r["doc_key"], r["scope_type"], r["versions"]) for r in rows))

    async def waiting_counts(_org: str, _namespace: str) -> dict[str, int]:
        return {}

    monkeypatch.setattr(settings, "content_cutover_page_documents", 2)
    monkeypatch.setattr(cutover_store, "org_version_keys", org_version_keys)
    monkeypatch.setattr(cutover_store, "waiting_counts", waiting_counts)
    monkeypatch.setattr(shard_writes, "insert", insert)
    entry = _row((RUN_MODEL,))
    await content_cutover._waits(None, entry, waiting, content_cutover.Expected())  # type: ignore[arg-type]
    assert reads == [keys[:2], keys[2:]]
    # A row per hold the wait names, (1, 2).
    first = [
        (keys[0], "namespace", [1]),
        (keys[0], "namespace_list", [1]),
        (keys[1], "namespace", [2]),
    ]
    assert inserts == [sorted(2 * first), 2 * [(keys[2], "namespace", [3])]]


async def _refused_before_placing(monkeypatch: pytest.MonkeyPatch, *rows: Any) -> str:
    """The refusal of a copy of a namespace whose waiting rows main holds are `rows`, which
    fails when it comes after the namespace is placed."""

    async def not_done(_org: str, _namespace: str) -> bool:
        return False

    async def waiting(_org: str, _namespace: str) -> list[dict[str, Any]]:
        return list(rows)

    async def place(*_: Any) -> Any:
        raise AssertionError("the namespace was placed")

    monkeypatch.setattr(cutover_store, "done", not_done)
    monkeypatch.setattr(cutover_store, "waiting", waiting)
    monkeypatch.setattr(content_cutover, "_place", place)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover.cutover_namespace("acme", "docs")
    return str(refused.value)


@pytest.mark.parametrize(
    "scope_type",
    [
        "speaker",
        "speaker_derived",
        "speaker_derived_scrub",
        "speaker_added",
        "speaker_added_below",
        "label_reached_drafts",
    ],
)
async def test_a_wait_no_shard_step_runs_refuses_the_namespace_before_it_is_placed(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when the copy carries a wait whose step no shard runs at the release, which
    step 9 would write done on main with its erasure never run on the shard's copy; or when
    the refusal comes after the namespace is placed, so every run places and copies it whole
    only to refuse it again."""
    refusal = await _refused_before_placing(
        monkeypatch, _wait("user_id"), _wait("namespace"), _wait(scope_type)
    )
    assert refusal.startswith("'acme/docs': erasures waiting on a legal hold")
    assert f"by scope: {{'{scope_type}': 1}}" in refusal


@pytest.mark.parametrize("scope_type", ["user_id", "namespace", "namespace_list", "label_reached"])
async def test_a_wait_that_names_no_hold_refuses_the_namespace_before_it_is_placed(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when the copy takes a waiting row that names no hold, as a restore's record
    writes for a document no active hold covers: it carries no shard row, the verify expects
    none, and step 9 would write the row done with the document left on the shard, never
    erased."""
    refusal = await _refused_before_placing(
        monkeypatch, _wait("user_id"), _wait(scope_type, hold_ids=[])
    )
    assert refusal.startswith("'acme/docs': erasures waiting on no legal hold")
    assert f"by scope: {{'{scope_type}': 1}}" in refusal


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
    assert await content_cutover_run.copy() == content_cutover_run.Report()
    assert await content_cutover_run.run() == content_cutover_run.Report()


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
    backed_up: Sequence[int],
    with_heads: Sequence[str] = ("docs",),
    marked: Sequence[str] = ("docs",),
) -> list[str]:
    """A cell whose copy ended for every org at `COPIED_AT` when `copied`, with copies on
    shards 1 and 2, the backups of those `backed_up` names verified; main holds document
    heads of org acme's namespaces `with_heads`, and those `marked` verified. What step 9
    went on to do."""
    did: list[str] = []

    async def migrated() -> dict[int, list[Entry]]:
        return {1: [], 2: []}

    async def record(name: str, key: str = "") -> str:
        if name == cutover_store.COPIED:
            return COPIED_AT if copied else ""
        assert name == cutover_store.BACKED_UP
        return pg_cursors.DONE if int(key) in backed_up else ""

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
    did = _cell(monkeypatch, copied=False, backed_up=(1, 2))
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.finish()
    assert str(refused.value) == "the cutover's copy has not ended for every org: run it again"
    assert did == []


OWED_TEXT = (
    "namespaces that a document head or a sync member of main names with no verified copy "
    "after the copy ended, 1 in all: 'acme/later'; no run copies them, and main's tables stay, "
    "since main may hold documents or sync state of them that no shard holds. Only a bug "
    "leaves one and no step clears it: report it to Loom's maintainers on the bug form "
    "(`loom report --open` opens it), the names redacted if they are private. The deployment "
    "serves meanwhile, and erasure still reaches main's tables"
)


async def test_step_9_refuses_while_a_namespace_main_names_did_not_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 trusts the record that the copy ended once main took documents
    into a namespace with no verified copy, or once an org's marks were cleared: the drop
    would lose the namespace's only copy."""
    did = _cell(monkeypatch, copied=True, backed_up=(1, 2), with_heads=("docs", "later"))
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.finish()
    assert str(refused.value) == OWED_TEXT
    assert did == []


async def test_step_9_refuses_while_a_shard_lacks_a_verified_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 drops main's tables while a shard holds the only copy of what it
    copied, the copied rows having gone through no batch."""
    did = _cell(monkeypatch, copied=True, backed_up=(1,))
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.finish()
    assert str(refused.value) == "content shards with no verified backup: 2"
    assert did == []


async def test_step_9_passes_its_checks_once_every_namespace_verified_and_backed_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 refuses once the copy ended, no namespace is owed a copy and every
    shard's backup verified: it would never drop."""
    did = _cell(monkeypatch, copied=True, backed_up=(1, 2))

    async def stop(_names: Sequence[str]) -> list[str]:
        did.append("class_tables")
        raise RuntimeError("past the checks")

    monkeypatch.setattr(cutover_store, "class_tables", stop)
    with pytest.raises(RuntimeError, match="past the checks"):
        await content_cutover_run.finish()
    assert did == ["class_tables"]


async def test_step_9_deletes_a_namespaces_documents_class_rows_through_mutate_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 9 sends its delete of the documents class's rows from a cell table
    without `ch.mutate_org`, which checks the delete against a move of the org."""
    sent: list[tuple[Any, ...]] = []

    async def mutate_org(orgs: Any, sql: str, params: Any = None, **kwargs: Any) -> int:
        sent.append((list(orgs), sql.split(" WHERE")[0], params, kwargs))
        return 0

    monkeypatch.setattr(ch, "mutate_org", mutate_org)
    await cutover_store.delete_documents_class("loom.vector_centroids", "acme", ["b", "a"])
    assert sent == [
        (["acme"], "DELETE FROM loom.vector_centroids", {"org": "acme", "ns": ["a", "b"]}, {})
    ]


def _backups_of(
    monkeypatch: pytest.MonkeyPatch, recorded: Sequence[int], held: list[bool]
) -> list[str]:
    """Shards 1 and 2 holding copies, the backups of those `recorded` names verified, each
    a service's backup found done at once; each check of shard 1's copies answers the next
    of `held` (gone for False), shard 2's always held. What step 8 did, in order."""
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
        return pg_cursors.DONE if int(key) in recorded else ""

    async def set_record(name: str, position: str, key: str = "") -> None:
        did.append(f"recorded {key} {position}")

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
    did = _backups_of(monkeypatch, (), held=[True, False])
    with pytest.raises(content_cutover_run.ShardLost):
        await content_cutover_run.back_up_all(datetime.fromisoformat(COPIED_AT))
    assert did == ["checked 1", "backup 1", "checked 1"]


async def test_step_8_backs_up_each_shard_whose_backup_did_not_verify_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run stopped in step 8 waits again for a backup it verified, or skips
    one it did not."""
    did = _backups_of(monkeypatch, (1,), held=[])
    assert await content_cutover_run.back_up_all(datetime.fromisoformat(COPIED_AT)) == [2]
    assert did == ["checked 2", "backup 2", "checked 2", f"recorded 2 {pg_cursors.DONE}"]


def _copies(monkeypatch: pytest.MonkeyPatch, copied: str, namespaces: list[str]) -> list[str]:
    """A cell with org acme whose copy ended at `copied` ('' for never) and whose copy of
    acme copies `namespaces`. What the run did."""
    did: list[str] = []

    async def record(name: str, key: str = "") -> str:
        assert name == cutover_store.COPIED
        did.append("read the end")
        return copied

    async def orgs() -> list[str]:
        return ["acme"]

    async def cutover_org(org: str) -> list[str]:
        # Refuses a statement on a guarded table outside `migrating()`.
        table = min(shard_replaced_tables.GUARDED)
        await shard_replaced_tables.guard(f"SELECT 1 FROM {table}", None, None)
        did.append(f"copied {org}")
        return namespaces

    async def set_record(name: str, position: str, key: str = "") -> None:
        assert name == cutover_store.COPIED
        did.append("recorded the end")

    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "orgs", orgs)
    monkeypatch.setattr(cutover_store, "set_record", set_record)
    monkeypatch.setattr(content_cutover, "cutover_org", cutover_org)
    return did


def _lease(monkeypatch: pytest.MonkeyPatch, did: list[str], busy: int = 0) -> None:
    """The `content-cutover` lease, which another process holds for the first `busy` takes;
    each take noted in `did`."""
    takes = 0

    @asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[None]:
        nonlocal takes
        takes += 1
        if takes <= busy:
            did.append("lease busy")
            raise leases.LeaseBusy(name)
        did.append(f"took {name}")
        yield

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(content_cutover_run, "POLL_S", 0.0)


async def test_the_copy_takes_every_org_under_the_lease_and_records_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copy a boot runs before it serves copies outside the cutover's lease
    or the guard's `migrating()`, or does not record its end."""
    did = _copies(monkeypatch, "", ["docs"])
    _lease(monkeypatch, did)
    report = await content_cutover_run.copy()
    assert did == [
        "read the end",
        "took content-cutover",
        "read the end",
        "copied acme",
        "recorded the end",
    ]
    assert report.copied == [quoted_scope("acme", "docs")]
    assert report.copied_at is not None
    assert report.copied_at > datetime.fromisoformat(COPIED_AT)


async def test_the_copy_after_its_end_copies_nothing_and_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy after the end takes the lease: every boot calls it, and its take
    could make a run's take for steps 8 and 9 raise LeaseBusy."""
    did = _copies(monkeypatch, COPIED_AT, [])
    _lease(monkeypatch, did)
    report = await content_cutover_run.copy()
    assert did == ["read the end"]
    assert report.copied == [] and report.copied_at == datetime.fromisoformat(COPIED_AT)


async def test_the_copy_waits_for_another_process_to_record_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a process that starts beside the one copying raises LeaseBusy, which
    would stop its start, or copies once the other recorded the end."""
    did = _copies(monkeypatch, "", ["docs"])
    _lease(monkeypatch, did, busy=5)
    ends = iter(["", "", COPIED_AT])

    async def record(name: str, key: str = "") -> str:
        assert name == cutover_store.COPIED
        did.append("read the end")
        return next(ends)

    monkeypatch.setattr(cutover_store, "record", record)
    report = await content_cutover_run.copy()
    assert did == ["read the end", "lease busy"] * 2 + ["read the end"]
    assert report.copied == [] and report.copied_at == datetime.fromisoformat(COPIED_AT)


async def test_the_copy_takes_over_when_the_other_process_lets_the_lease_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a process waits for an end that the process holding the lease never
    records, such as one whose copy failed or that stopped."""
    did = _copies(monkeypatch, "", ["docs"])
    _lease(monkeypatch, did, busy=1)
    report = await content_cutover_run.copy()
    assert did == [
        "read the end",
        "lease busy",
        "read the end",
        "took content-cutover",
        "read the end",
        "copied acme",
        "recorded the end",
    ]
    assert report.copied == [quoted_scope("acme", "docs")]


async def test_the_copy_raises_a_lease_it_takes_that_another_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copy's wait for another process takes in a LeaseBusy of another
    lease, raised inside the copy."""
    did = _copies(monkeypatch, "", ["docs"])
    _lease(monkeypatch, did)
    # A wait would find the end recorded and return, where the copy raises.
    ends = iter(["", "", COPIED_AT])

    async def record(name: str, key: str = "") -> str:
        did.append("read the end")
        return next(ends)

    async def cutover_org(org: str) -> list[str]:
        raise leases.LeaseBusy("other")

    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(content_cutover, "cutover_org", cutover_org)
    with pytest.raises(leases.LeaseBusy, match="other"):
        await content_cutover_run.copy()
    assert did == ["read the end", "took content-cutover", "read the end"]


async def test_a_run_whose_copy_another_process_ended_takes_steps_8_and_9(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run does not wait through `copy` for the end another process's copy
    records, or takes steps 8 and 9 without the lease: it would back up from no recorded
    end, or verify a backup beside another run."""
    did: list[str] = []
    _lease(monkeypatch, did, busy=1)
    ends = iter(["", COPIED_AT])

    async def record(name: str, key: str = "") -> str:
        did.append(f"read {name}")
        return next(ends) if name == cutover_store.COPIED else ""

    async def dropped() -> bool:
        return False

    async def back_up_all(copied_at: datetime) -> list[int]:
        did.append(f"step 8 since {copied_at.isoformat()}")
        return [1]

    async def finish() -> None:
        did.append("step 9")

    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "heads_dropped", dropped)
    monkeypatch.setattr(content_cutover_run, "back_up_all", back_up_all)
    monkeypatch.setattr(content_cutover_run, "finish", finish)
    report = await content_cutover_run.run()
    assert did == [
        f"read {cutover_store.COPIED}",
        "lease busy",
        f"read {cutover_store.COPIED}",
        "took content-cutover",
        f"read {cutover_store.FINISHED}",
        f"step 8 since {COPIED_AT}",
        "step 9",
    ]
    assert report == content_cutover_run.Report(
        copied_at=datetime.fromisoformat(COPIED_AT), backed_up=[1], finished=True
    )


async def test_a_run_after_the_copy_ended_backs_up_and_leaves_step_9_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run after the copy ended copies a namespace a document head or a sync
    member of main names with no verified copy, or stops at the copy on it: a copy from
    main's tables deletes the rows the deployment served on its shard since, and the shards
    that serve still need step 8's backups. Step 8 runs, and step 9 refuses, naming the
    namespace."""
    did: list[str] = []

    async def record(name: str, key: str = "") -> str:
        return COPIED_AT if name == cutover_store.COPIED else ""

    async def unverified() -> list[tuple[str, str]]:
        return [("acme", "later")]

    async def dropped() -> bool:
        return False

    async def orgs() -> list[str]:
        raise AssertionError("a run after the copy ended copied")

    @asynccontextmanager
    async def lease(_name: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def back_up_all(copied_at: datetime) -> list[int]:
        did.append(f"step 8 since {copied_at.isoformat()}")
        return [1]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(cutover_store, "unverified", unverified)
    monkeypatch.setattr(cutover_store, "heads_dropped", dropped)
    monkeypatch.setattr(cutover_store, "orgs", orgs)
    monkeypatch.setattr(content_cutover_run, "back_up_all", back_up_all)
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.run()
    assert str(refused.value) == OWED_TEXT
    assert did == [f"step 8 since {COPIED_AT}"]


def _rebuilt(
    monkeypatch: pytest.MonkeyPatch, copied: str, run: content_restores.Run | None = None
) -> list[datetime]:
    """A cell whose copy ended at `copied`, no shard's backup verified and main's tables
    kept, where a rebuild takes the lease at once and shard 1's open restore is `run`: the
    bases the rebuild's restores start from."""
    bases: list[datetime] = []

    async def open_run(_shard: int, _org: str) -> content_restores.Run | None:
        return run

    async def record(name: str, key: str = "") -> str:
        return copied if name == cutover_store.COPIED else ""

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
    monkeypatch.setattr(content_restores, "open_run", open_run)
    monkeypatch.setattr(content_restore, "restore_shard", restore_shard)
    return bases


def _hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


# The replay reads the logs from an hour before the copy's end, kept BATCH_LOG_DAYS, and a
# rebuild leaves itself a day: the last hour after the copy's end a rebuild may start in,
# and the last one a rebuild past its copy may go on in.
_LAST_HOUR = (BATCH_LOG_DAYS - 1) * 24 - 1
_LAST_REPLAY_HOUR = BATCH_LOG_DAYS * 24 - 1


async def test_a_rebuild_replays_from_the_copys_end(monkeypatch: pytest.MonkeyPatch) -> None:
    copied = _hours_ago(_LAST_HOUR - 0.1)
    bases = _rebuilt(monkeypatch, copied)
    await content_cutover_run.rebuild(1)
    assert bases == [datetime.fromisoformat(copied)]


async def test_a_rebuild_refuses_within_a_day_of_the_batch_logs_dropping_its_first_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rebuild starts while the batch logs may drop rows written since an hour
    before the copy ended before it replays them, after its copy from main's tables: those
    writes would be left out without a word. Its refusal names a backup that started after
    the copy's end, and says that with none no restore brings back every write."""
    bases = _rebuilt(monkeypatch, _hours_ago(_LAST_HOUR + 0.1))
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.rebuild(1)
    assert "from a backup that started after that end" in str(refused.value)
    assert str(refused.value).endswith(
        "With none, no restore brings back every write the shard took since the copy"
    )
    assert bases == []


def _open(step: str, copied: str, backup: str = content_restore.BASE_NAME) -> content_restores.Run:
    started = datetime.fromisoformat(copied)
    return content_restores.Run("", uuid.UUID(int=3), 1, step, started, backup, started)


@pytest.mark.parametrize(
    ("step", "hours", "goes_on"),
    [
        ("fenced", _LAST_HOUR - 0.1, True),
        ("fenced", _LAST_HOUR + 0.1, False),
        ("restored", _LAST_HOUR + 0.1, True),
        ("restored", _LAST_REPLAY_HOUR - 0.1, True),
        ("restored", _LAST_REPLAY_HOUR + 0.1, False),
    ],
    ids=("copying", "copying-late", "replaying", "replaying-last-hour", "replaying-late"),
)
async def test_a_stopped_rebuild_goes_on_while_the_batch_logs_hold_what_it_replays(
    monkeypatch: pytest.MonkeyPatch, step: str, hours: float, goes_on: bool
) -> None:
    """Fails when a rebuild stopped past its copy is held to the day a copy needs, though
    only its replay is left and its namespaces stay `restoring` until it ends, or when a
    stopped one goes on once the batch logs may drop what it replays. Its refusal names
    the open run, which a restore from a backup does not take over."""
    copied = _hours_ago(hours)
    bases = _rebuilt(monkeypatch, copied, _open(step, copied))
    if goes_on:
        await content_cutover_run.rebuild(1)
        assert bases == [datetime.fromisoformat(copied)]
        return
    with pytest.raises(content_cutover_run.CutoverRefused) as refused:
        await content_cutover_run.rebuild(1)
    assert f"its rebuild, open as restore run {uuid.UUID(int=3)}, replays them" in str(
        refused.value
    )
    assert bases == []


async def test_a_rebuild_leaves_an_open_restore_from_a_backup_to_the_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rebuild judges an open restore of the shard from a backup by its own
    bound on the batch logs: the restore refuses to go on from another source, and names
    the run's own."""
    copied = _hours_ago(_LAST_REPLAY_HOUR + 1)
    bases = _rebuilt(monkeypatch, copied, _open("fenced", copied, backup="b1"))
    await content_cutover_run.rebuild(1)
    assert bases == [datetime.fromisoformat(copied)]
