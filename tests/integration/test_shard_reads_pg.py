"""A content namespace's reads by address on a Postgres database and content shards of the
test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#get-list-and-grep):
a get serves the written text opened under its source key, and a history read decides access
by the newest head; a list pages the namespace's heads in key order, leaving out what the
caller cannot read; a grep narrows by its terms, or pages every document without one,
returns each matching line and resumes where its last page stopped, a page holding the
documents whose text fits it; the head functions answer the written heads, and the live ones
leave out a deleted head; an outline rebuilds each chunk's window and counts the hidden
ones; a bot's rule is promoted while a live head serves its document; and another org's
documents of the same names are never read."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from server.core import content_directory, past_time, pg
from server.core.errors import AuthInsufficientError
from server.knowledge.app import content_search, shard_reads
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import segments
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.content_batch import Entry, Op, Read
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.hidden_text import passage_sha256
from server.knowledge.store import shard_heads, shard_tables
from server.knowledge.store import shard_reads as store
from server.memory.app import assistant_learnings
from server.memory.domain.assistant_rules import SOURCE_KIND as ASSISTANT_RULE_KIND
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration.test_content_writers_pg import _heads, _namespace, _narrow, _write
from tests.integration.test_vector_leg_pg import _group
from tests.unit.embedder_tokens import window_spec

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    content_search.reset()


def _uri(i: int) -> str:
    return f"doc://reads-{i}"


def _text(i: int) -> str:
    return f"first line of {i}\nthe zebra crossing\n" if i == 3 else f"plain text {i}\n"


async def _docs(entry: content_directory.Entry, count: int) -> None:
    writes = [_write(entry, _text(i), uri=_uri(i)) for i in range(count)]
    assert await cw.write(entry.org, entry.namespace, 0, writes) == [None] * count


def _sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The marker of each statement the reads send, as they are sent."""
    sent: list[str] = []
    real = store.run

    async def run(client: Any, sql: str, params: Any, s: Any) -> Any:
        sent.append(sql.split(" */", 1)[0] + " */")
        return await real(client, sql, params, s)

    monkeypatch.setattr(store, "run", run)
    return sent


async def test_a_get_serves_the_written_text_and_history_by_the_newest_head(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "sr-get")
    await _docs(entry, 4)
    [head] = await _heads(entry, _uri(3))
    edit = _write(
        entry, "the edited text\n", Read(head.content_version, head.head_version), uri=_uri(3)
    )
    edit = replace(edit, revision=2)
    assert await cw.write(entry.org, entry.namespace, 0, [edit]) == [None]
    sent = _sent(monkeypatch)
    caller = principals()
    got = await shard_reads.get(entry.org, entry.namespace, _uri(3), caller)
    assert got.document is not None and got.coverage == []
    assert (got.document.text, got.document.revision) == ("the edited text\n", 2)
    assert sent == [store.GET]
    first = await shard_reads.get(entry.org, entry.namespace, _uri(3), caller, revision=1)
    assert first.document is not None and first.document.text == _text(3)
    # Read at the time main answers its stamp as, the edit is the version live; a
    # microsecond before, the first one is.
    edited = max(h.content_version for h in await _heads(entry, _uri(3)))
    for at, text in (
        (past_time.bound_time(edited), "the edited text\n"),
        (past_time.bound_time(edited) - timedelta(microseconds=1), _text(3)),
    ):
        then = await shard_reads.get(entry.org, entry.namespace, _uri(3), caller, known_as_of=at)
        assert then.document is not None and then.document.text == text
    # Narrowed to ana, the document and its earlier revision leave everyone else's reads.
    narrow = _narrow(entry)
    await _group(entry, _uri(3), narrow)
    for revision in (None, 1):
        found = await shard_reads.get(
            entry.org, entry.namespace, _uri(3), caller, revision=revision
        )
        assert found.document is None
    ana = caller | {narrow.members[0].principal}
    found = await shard_reads.get(entry.org, entry.namespace, _uri(3), ana, revision=1)
    assert found.document is not None and found.document.text == _text(3)
    # A document never written answers as missing.
    missing = await shard_reads.get(entry.org, entry.namespace, "doc://none", caller)
    assert missing.document is None


async def test_a_list_pages_the_readable_heads_in_key_order(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "sr-list")
    await _docs(entry, 6)
    narrow = _narrow(entry)
    await _group(entry, _uri(3), narrow)
    sent = _sent(monkeypatch)
    caller = principals()
    seen: list[str] = []
    after = None
    for _ in range(6):
        page = await shard_reads.list_page(entry.org, entry.namespace, caller, limit=2, after=after)
        seen += [d.source_uri for d in page.documents]
        after = page.after
        if after is None:
            break
    by_key = sorted((doc_address(_uri(i)), _uri(i)) for i in range(6) if i != 3)
    assert seen == [uri for _, uri in by_key]
    # A page's statements: the list's own, and the read of its live rows' parse records.
    assert {s for s in sent if shard_tables.TABLES not in s} == {store.LIST}
    # Widened back, the document is listed again.
    await _group(entry, _uri(3), namespace_group(entry.ns_id, DIRECT))
    page = await shard_reads.list_page(entry.org, entry.namespace, caller, limit=10)
    assert len(page.documents) == 6 and page.after is None


async def test_a_grep_narrows_by_its_terms_and_pages_every_document_without_one(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "sr-grep")
    other = await _namespace(shards, "sr-grep-other")
    await _docs(entry, 8)
    await _docs(other, 8)
    sent = _sent(monkeypatch)
    caller = principals()
    found = await shard_reads.grep(entry.org, [entry.namespace], caller, "the zebra crossing")
    assert [(f.namespace, f.source_uri, f.line, f.text) for f in found.lines] == [
        ("docs", _uri(3), 2, "the zebra crossing")
    ]
    assert found.after is None and sent == [store.GREP_TERMS, store.GREP_SIZES, store.GREP]
    # A pattern that holds no whole word reads every document, a page at a time.
    sent.clear()
    monkeypatch.setattr(settings, "knowledge_content_grep_page_documents", 3)
    found = await shard_reads.grep(entry.org, [entry.namespace], caller, "ebra")
    assert [(f.source_uri, f.line) for f in found.lines] == [(_uri(3), 2)]
    assert found.scanned == 8 and sent == [store.GREP_SIZES, store.GREP] * 3
    # A limit stops at its line and the next page resumes after it.
    found = await shard_reads.grep(entry.org, [entry.namespace], caller, "text", limit=2)
    assert len(found.lines) == 2 and found.after is not None
    rest = await shard_reads.grep(
        entry.org, [entry.namespace], caller, "text", limit=10, after=found.after
    )
    assert len(found.lines) + len(rest.lines) == 7 and rest.after is None


async def test_a_narrowed_grep_resumes_past_each_page_and_narrows_again(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "sr-grep-narrowed")
    await _docs(entry, 8)
    sent = _sent(monkeypatch)
    caller = principals()
    # Two candidates a narrowing and two documents a page: the seven documents holding the
    # whole word "text" take several narrowings, and each call resumes where the last ended.
    monkeypatch.setattr(settings, "knowledge_content_grep_candidates", 2)
    monkeypatch.setattr(settings, "knowledge_content_grep_page_documents", 2)
    seen: list[tuple[str, int]] = []
    after = None
    for _ in range(10):
        found = await shard_reads.grep(
            entry.org, [entry.namespace], caller, "plain text ", limit=3, after=after
        )
        seen += [(f.source_uri, f.line) for f in found.lines]
        after = found.after
        if after is None:
            break
    by_key = sorted((doc_address(_uri(i)), _uri(i)) for i in range(8) if i != 3)
    assert seen == [(uri, 1) for _, uri in by_key]
    assert sent.count(store.GREP_TERMS) >= 4


def _chunked(entry: content_directory.Entry, text: str, uri: str) -> Entry:
    """A write of `text` whose segments the text chunker cut."""
    found = segments.of_chunks(text, chunk_document(text, spec=window_spec(40, 0.82)))
    return replace(_write(entry, text, uri=uri), segments=tuple(found), contexts=("",) * len(found))


async def test_a_grep_page_holds_the_documents_whose_text_fits(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents longer than a page's text are read one a page, narrowed or not: every
    match once, in key order, across calls that each resume where the last stopped. Their
    heading lines sit past their last window, so a page sized by the last window's end
    would hold several of them."""
    entry = await _namespace(shards, "sr-grep-fit")
    tail = "# Filler heading\n" * 80
    writes = [_chunked(entry, f"plain text {i}\n{tail}", _uri(i)) for i in range(6)]
    assert all(max(s.window_end for s in w.segments) < 200 for w in writes)
    assert await cw.write(entry.org, entry.namespace, 0, writes) == [None] * 6
    monkeypatch.setattr(settings, "knowledge_content_grep_page_chars", 1024)
    monkeypatch.setattr(settings, "knowledge_content_grep_page_documents", 4)
    monkeypatch.setattr(settings, "knowledge_content_grep_candidates", 3)
    pages: list[int] = []
    real = store.run

    async def run(client: Any, sql: str, params: Any, s: Any) -> Any:
        if sql.startswith(store.GREP):
            pages.append(len(params["g_docs"]))
        return await real(client, sql, params, s)

    monkeypatch.setattr(store, "run", run)
    caller = principals()
    by_key = [uri for _, uri in sorted((doc_address(_uri(i)), _uri(i)) for i in range(6))]
    # "plain text " narrows by the whole word "text"; "lain tex" holds none.
    for pattern in ("plain text ", "lain tex"):
        pages.clear()
        seen: list[tuple[str, int]] = []
        after = None
        for _ in range(10):
            found = await shard_reads.grep(
                entry.org, [entry.namespace], caller, pattern, limit=2, after=after
            )
            seen += [(f.source_uri, f.line) for f in found.lines]
            after = found.after
            if after is None:
                break
        assert seen == [(uri, 1) for uri in by_key]
        assert pages and set(pages) == {1}


async def test_the_head_functions_answer_the_written_heads(shards: Shards) -> None:
    entry = await _namespace(shards, "sr-heads")
    await _docs(entry, 3)
    found = await shard_heads.heads(entry.org, entry.namespace, [_uri(0), _uri(1), "doc://none"])
    assert sorted(found) == [_uri(0), _uri(1)]
    [written] = await _heads(entry, _uri(0))
    assert found[_uri(0)].row["version"] == written.content_version
    assert found[_uri(0)].row["deleted"] == 0 and found[_uri(0)].row["revision"] == 1
    revisions = await shard_heads.head_revisions(entry.org, entry.namespace, {_uri(2): 0})
    assert revisions[_uri(2)].revision == 1 and not revisions[_uri(2)].deleted
    lists = await shard_heads.head_lists(entry.org, entry.namespace, [_uri(0)])
    assert lists == {_uri(0): ""}  # a namespace-wide group


async def test_the_live_heads_are_the_written_heads_not_deleted(shards: Shards) -> None:
    """Which of some addresses have a live head, as the learnings ask: not a deleted one,
    nor an address never written."""
    entry = await _namespace(shards, "sr-live")
    await _docs(entry, 3)
    [head] = await _heads(entry, _uri(1))
    over = Read(head.content_version, head.head_version)
    delete = Entry(_uri(1), Op.DELETE, over=over, content_version=head.content_version)
    assert await cw.write(entry.org, entry.namespace, 0, [delete]) == [None]
    uris = [_uri(0), _uri(1), "doc://none"]
    assert await shard_reads.live(entry.org, entry.namespace, uris) == {_uri(0)}


async def test_an_outline_rebuilds_each_window_and_counts_the_hidden_chunks(
    shards: Shards,
) -> None:
    """An outline reads the current version's segments as a get reads them, each chunk its
    window's text, heading path and start; a chunk the original hid is left out and
    counted unless the head shows its passage, and asking for it is refused to a caller
    that is no person over HTTP."""
    entry = await _namespace(shards, "sr-outline")
    parts = ["intro line\n", "secret line\n", "closing line\n"]
    secret = passage_sha256(parts[1].strip())
    starts = [0, len(parts[0]), len(parts[0]) + len(parts[1])]
    found = tuple(
        segments.Segment(
            chunk=i,
            chunk_count=3,
            window_start=starts[i],
            window_end=starts[i] + len(part),
            text=part,
            path=("Intro",) if i == 0 else (),
            hidden=int(i == 1),
            hidden_reason="secret" if i == 1 else "",
            hidden_passage=segments.passage_id(secret) if i == 1 else 0,
        )
        for i, part in enumerate(parts)
    )
    text = "".join(parts)
    write = replace(_write(entry, text, uri=_uri(0)), segments=found, contexts=("",) * 3)
    shown = replace(write, source_uri=_uri(1), head={"hidden_visible": [found[1].hidden_passage]})
    assert await cw.write(entry.org, entry.namespace, 0, [write, shown]) == [None, None]
    caller = principals()
    read = await shard_reads.outline(entry.org, entry.namespace, _uri(0), caller)
    assert read.outline is not None and read.coverage == []
    assert [(c.idx, c.text, c.section_path, c.char_start) for c in read.outline.chunks] == [
        (0, parts[0], ("Intro",), 0),
        (2, parts[2], (), starts[2]),
    ]
    assert read.outline.hidden_omitted == 1 and read.outline.labels == {}
    # Its passage shown by the head, the chunk is served as a search serves it, under its
    # label.
    read = await shard_reads.outline(entry.org, entry.namespace, _uri(1), caller)
    assert read.outline is not None and read.outline.hidden_omitted == 0
    assert [c.text for c in read.outline.chunks] == parts
    assert read.outline.labels == {1: "secret"}
    with pytest.raises(AuthInsufficientError):
        await shard_reads.outline(entry.org, entry.namespace, _uri(0), caller, include_hidden=True)
    # Narrowed to ana, the document is missing to everyone else.
    await _group(entry, _uri(0), _narrow(entry))
    hidden = await shard_reads.outline(entry.org, entry.namespace, _uri(0), caller)
    assert hidden.outline is None
    missing = await shard_reads.outline(entry.org, entry.namespace, "doc://none", caller)
    assert missing.outline is None


async def test_a_rule_is_promoted_while_a_live_head_serves_its_document(shards: Shards) -> None:
    """The learnings' check of a bot's rule on a content namespace: a `learning://` document
    of one of its rules under the key with a live head; none for another bot, or once the
    document is deleted."""
    entry = await _namespace(shards, "sr-rule")
    cid = uuid.uuid4()
    await pg.execute(
        "INSERT INTO loom.learning_candidates (org, namespace, candidate_id, agent, memory_key, "
        "memory_type, proposed_value, status, proposed_at, version, source_kind) "
        "VALUES ($1, $2, $3, 'support-bot', 'rule/escalate', 'semantic', '\"a rule\"', "
        "'promoted', now(), 2, $4)",
        entry.org,
        entry.namespace,
        cid,
        ASSISTANT_RULE_KIND,
    )
    args = (entry.org, entry.namespace, "support-bot", "rule/escalate")
    assert not await assistant_learnings.shard_rule_promoted(*args)
    uri = f"learning://{cid}"
    rule = _write(entry, "a rule", uri=uri)
    assert await cw.write(entry.org, entry.namespace, 0, [rule]) == [None]
    assert await assistant_learnings.shard_rule_promoted(*args)
    assert not await assistant_learnings.shard_rule_promoted(
        entry.org, entry.namespace, "another-bot", "rule/escalate"
    )
    [head] = await _heads(entry, uri)
    over = Read(head.content_version, head.head_version)
    delete = Entry(uri, Op.DELETE, over=over, content_version=head.content_version)
    assert await cw.write(entry.org, entry.namespace, 0, [delete]) == [None]
    assert not await assistant_learnings.shard_rule_promoted(*args)
