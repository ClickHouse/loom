"""A content namespace stores each chunk's text once, as a segment of its window's new text
(docs/architecture/content-shards.md#segments): for every chunker path the segments join
back to the document's text, start at offset 0 with no gap and no overlap, and rebuild each
window the chunkers cut, with its context, byte for byte; each carries its chunk's
hidden-text mark; a row seals its text with its heading path, level and index, its noise
label and its speakers, so it opens alone, and opens only at its own place; a read knows
from the rows' chunk count whether it holds a whole version."""

from __future__ import annotations

import dataclasses
import json
import re
import zlib
from pathlib import Path
from typing import Any

import pytest

from loom_extractor import extract
from server.knowledge.app import window_settings, writes
from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain import chunking, hidden_text
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain import segments as sg
from server.knowledge.domain.chunking import (
    Chunk,
    TextShape,
    TurnSpan,
    WindowSpec,
    chunk_document,
    embed_input_digest,
    embedding_text,
    window_context,
)
from server.knowledge.domain.extract import parse_artifact, structural
from tests.unit.embedder_tokens import TokenEmbedder, set_windows, window_spec

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "windows"
# fixture -> the shape it is written with: one per content class, as
# tests/unit/test_windows_fit_embedder.py writes them, a chat's and a transcript's with
# their turns.
SHAPES: dict[str, TextShape] = {
    "prose.md": TextShape(title="Reading room", description="Rules", name="guide.md"),
    "code.py.txt": TextShape(title="Inventory", name="src/inventory.py"),
    "rows.json": TextShape(title="Orders", name="orders.json"),
    "rows.csv": TextShape(title="Orders", name="orders.csv"),
    "mixed.md": TextShape(title="Parts", name="parts.md"),
    "thread.md": TextShape(title="Printers", kind="chat"),
    "meeting.md": TextShape(title="Weekly review", kind="meeting"),
    "cjk.md": TextShape(title="阅览室", name="guide.md"),
}
SHARES = (0.82, 1.0)
ORG_ID, NS_ID, VERSION = 7, 11, 1_700_000_000_000_000_000
DOC = cs.doc_address("doc://guide")


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _shape(name: str) -> TextShape:
    shape = SHAPES[name]
    turns = FIXTURES / f"{Path(name).stem}.turns.json"
    if not turns.exists():
        return shape
    spans = tuple(TurnSpan(**t) for t in json.loads(turns.read_text(encoding="utf-8")))
    return TextShape(shape.title, shape.description, shape.mime_type, shape.name, shape.kind, spans)


def _planned(text: str, shape: TextShape) -> tuple[list[Chunk], WindowSpec]:
    """The chunks the write cuts of `text` (`writes.chunk_text`), and its window spec."""
    counter = TokenEmbedder(limit=64)
    chunks = writes.chunk_text(text, shape=shape, counter=counter)
    return chunks, window_settings.window_spec(text, shape, counter)


def _check(text: str, found: list[sg.Segment], chunks: list[Any], spec: WindowSpec) -> None:
    """The segments tile `text` from 0 and rebuild every chunk's window and input digest."""
    assert sg.join(found) == text
    assert [s.chunk for s in found] == list(range(len(chunks)))
    assert found[0].start == 0
    for a, b in zip(found, found[1:], strict=False):
        assert b.start == a.start + len(a.text)
    context = window_context(spec)
    for i, c in enumerate(chunks):
        assert sg.window_text(found, i) == c.text, i
        rebuilt = sg.window(found, i, context)
        assert rebuilt == embedding_text(c.context, c.text), i
        assert embed_input_digest(rebuilt) == embed_input_digest(embedding_text(c.context, c.text))


@pytest.mark.parametrize("share", SHARES)
@pytest.mark.parametrize("name", sorted(SHAPES))
def test_every_text_chunker_path_joins_back_and_rebuilds_its_windows(
    name: str, share: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_windows(monkeypatch, 48, share)
    text = _text(name)
    chunks, spec = _planned(text, _shape(name))
    assert len(chunks) > 2
    _check(text, sg.of_chunks(text, chunks), chunks, spec)


@pytest.mark.parametrize("share", SHARES)
@pytest.mark.parametrize("name", ["prose.md", "rows.csv", "code.py.txt", "mixed.md"])
def test_an_extracted_files_packed_blocks_join_back_and_rebuild_their_windows(
    name: str, share: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_windows(monkeypatch, 48, share)
    shape = SHAPES[name]
    a = extract(_text(name).encode(), shape.name or name)
    artifact = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    rendered = render_text(artifact)
    spec = window_settings.window_spec(rendered.content, shape, TokenEmbedder(limit=64))
    chunks = structural.chunk_artifact(artifact, spec=spec)
    assert len(chunks) > 2
    _check(rendered.content, sg.of_blocks(rendered.content, chunks), chunks, spec)


NO_HEADINGS = (
    "The plurality system awards the seat to the candidate with the most votes. " * 12
    + "\n\nA second paragraph follows the first one, with words of its own. " * 9
)


@pytest.mark.parametrize("share", SHARES)
@pytest.mark.parametrize(
    "text",
    [NO_HEADINGS, "", "\n \n", "# Only\n## Headings\n"],
    ids=["prose", "empty", "blank", "heads"],
)
def test_a_document_with_no_headings_or_no_text_joins_back(text: str, share: float) -> None:
    spec = window_spec(40, share, title="Plain", description="no headings")
    chunks = chunk_document(text, spec=spec)
    _check(text, sg.of_chunks(text, chunks), chunks, spec)


LEADING = """# Title line

Text of the first section, before any other heading, long enough for two windows of
its own when the window is small. It goes on for a while and then it stops.

## Second

<!-- loom: kept -->
The second section's body, after a heading line and a marker line.

```text
<!-- loom: inside a fence stays -->
```

### Third

The third section's body.
"""


@pytest.mark.parametrize("share", SHARES)
@pytest.mark.parametrize(
    "text",
    [LEADING, "---\ntitle: front\n---\n" + LEADING, "\n\n" + LEADING],
    ids=["heading", "frontmatter", "blank-lines"],
)
def test_text_outside_every_window_is_in_the_segment_before_it(text: str, share: float) -> None:
    spec = window_spec(32, share, title="Leading")
    chunks = chunk_document(text, spec=spec)
    found = sg.of_chunks(text, chunks)
    _check(text, found, chunks, spec)
    # Segment 0 holds what comes before the first window from offset 0: the heading line and
    # blank lines, while a frontmatter is a window of its own. No window holds a heading
    # line: the segment before its section's first window holds it.
    assert (chunks[0].char_start > 0) == (not text.startswith("---"))
    assert found[0].text.startswith(text[: chunks[0].char_start])
    for heading in ("# Title line", "## Second", "### Third"):
        (holder,) = [s for s in found if heading in s.text]
        assert heading not in sg.window_text(found, holder.chunk)
    # Main's chunker reads the marker line outside the fence as spaces, not the one inside.
    (marked,) = [s for s in found if s.blanks]
    assert [text[a:b] for a, b in marked.blanks] == ["<!-- loom: kept -->"]


def _hidden(text: str, passage: str, reason: str = "display_none") -> hidden_text.HiddenMarks:
    start = text.index(passage)
    sha = hidden_text.passage_sha256(passage)
    span = hidden_text.HiddenSpan(sha, reason, "p", start, start + len(passage))
    return hidden_text.HiddenMarks((span,), checked=True)


HIDDEN = "Shown words before the passage.\n\nThe secret passage the original hid.\n\nShown after."


def test_a_hidden_passage_is_a_chunk_of_its_own_and_its_segment_carries_its_mark() -> None:
    marks = _hidden(HIDDEN, "The secret passage the original hid.")
    spec = window_spec(200, 0.82)
    chunks = chunk_document(HIDDEN, spec=spec, apart=marks.ranges())
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    written = hidden_text.chunk_marks(ranges, marks.spans)  # as `writes._chunk_marks` marks
    found = sg.of_chunks(HIDDEN, chunks, written, marks.spans)
    _check(HIDDEN, found, chunks, spec)
    (hidden,) = [s for s in found if s.hidden]
    assert sg.window_text(found, hidden.chunk) == "The secret passage the original hid."
    sha = marks.spans[0].passage_sha256
    for s, mark in zip(found, written, strict=True):
        assert (s.hidden, s.hidden_reason) == (mark.hidden, mark.reason)
        assert s.hidden_passage == (
            int.from_bytes(bytes.fromhex(sha)[:8], "big") if mark.passage else 0
        )
    assert hidden.hidden_passage == sg.passage_id(sha) != 0


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_a_versions_segments_remarked_with_their_own_marks_are_the_same(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_windows(monkeypatch, 48, SHARES[0])
    text = _text(name)
    chunks, _ = _planned(text, _shape(name))
    found = sg.of_chunks(text, chunks, noise=[i % 2 == 0 for i in range(len(chunks))])
    assert sg.remarked(text, found, [hidden_text.VISIBLE] * len(found)) == found


def test_a_recheck_remarks_the_live_segments_as_a_write_of_the_new_marks_cuts_them() -> None:
    """A hidden-text recheck keeps the live version's windows and gives each chunk its new
    mark and the text its passages, as a write that cut the text with those marks."""
    marks = _hidden(HIDDEN, "The secret passage the original hid.")
    chunks = chunk_document(HIDDEN, spec=window_spec(200, 0.82), apart=marks.ranges())
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    written = hidden_text.chunk_marks(ranges, marks.spans)
    live = sg.of_chunks(HIDDEN, chunks)
    assert not any(s.hidden for s in live)
    found = sg.remarked(HIDDEN, live, written, marks.spans)
    assert found == sg.of_chunks(HIDDEN, chunks, written, marks.spans)
    assert [s.hidden for s in found].count(1) == 1


def test_an_extracted_hidden_block_keeps_its_mark_on_its_segment() -> None:
    page = (
        b"<html><body><h1>Guide</h1><p>Visible one.</p>"
        b'<p style="display:none">Hidden words.</p><p>Visible two.</p></body></html>'
    )
    a = extract(page, "page.html")
    artifact = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    rendered = render_text(artifact)
    spec = window_spec(300, 0.83)
    chunks = structural.chunk_artifact(artifact, spec=spec)
    written = [hidden_text.mark_for(*rendered.marks.get(c.block_ids[0], ("", ""))) for c in chunks]
    found = sg.of_blocks(rendered.content, chunks, written, rendered.spans)
    _check(rendered.content, found, chunks, spec)
    (hidden,) = [s for s in found if s.hidden]
    assert sg.window_text(found, hidden.chunk) == "Hidden words."
    assert hidden.hidden_reason == "display_none"
    assert hidden.hidden_passage == sg.passage_id(hidden_text.passage_sha256("Hidden words."))


KEYED = "SELECT id FROM orders;\nplain words here\n"


def test_a_segment_seals_its_chunks_keys_and_a_held_chunk_keeps_none() -> None:
    """A chunk's exact lookup keys ride its segment's sealed payload, so a restore and a
    recheck index them again: the text chunker's chunks and an extracted file's blocks carry
    theirs, a recheck keeps them, and a chunk that holds a held value's placeholder keeps
    none, as main's chunk row keeps none."""
    chunks = [
        Chunk(0, "SELECT id FROM orders;\n", char_start=0, keys=("sql:orders",)),
        Chunk(1, "plain words here\n", char_start=23),
    ]
    found = sg.of_chunks(KEYED, chunks)
    assert [s.keys for s in found] == [("sql:orders",), ()]
    key = cs.new_document_key()
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION)
    assert [p.get("keys") for p in _payloads(rows, key)] == [["sql:orders"], None]
    assert sg.opened(rows, key, ORG_ID, NS_ID, DOC, VERSION) == found
    assert sg.remarked(KEYED, found, [hidden_text.VISIBLE] * 2) == found

    sha = hidden_text.passage_sha256("SELECT id FROM orders;")
    held = hidden_text.ChunkMark(hidden_text.HELD, sha, 1)
    span = hidden_text.HiddenSpan(sha, hidden_text.HELD, "", 0, 22)
    marks = [held, hidden_text.VISIBLE]
    assert [s.keys for s in sg.of_chunks(KEYED, chunks, marks, [span])] == [(), ()]
    assert [s.keys for s in sg.remarked(KEYED, found, marks, [span])] == [(), ()]

    page = b"<html><body><h1>Guide</h1><p>Visible one.</p><p>Visible two.</p></body></html>"
    a = extract(page, "page.html")
    artifact = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    rendered = render_text(artifact)
    blocks = structural.chunk_artifact(artifact, spec=window_spec(300, 0.83))
    blocks[0] = dataclasses.replace(blocks[0], keys=("html:guide",))
    assert sg.of_blocks(rendered.content, blocks)[0].keys == ("html:guide",)


def _payloads(rows: list[dict[str, Any]], key: cs.DocumentKey) -> list[dict[str, Any]]:
    return [
        cs.unseal_bytes(
            r["enc"], key, cs.place("segments", "enc", ORG_ID, NS_ID, DOC, VERSION, r["chunk"])
        )
        for r in rows
    ]


@pytest.mark.parametrize("name", ["prose.md", "thread.md"])
def test_every_segment_holds_its_own_heading_path_and_speakers_and_opens_alone(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A passage read opens only the segments its window reaches into, so a segment carries
    its chunk's heading path and speakers itself, each left out when empty."""
    set_windows(monkeypatch, 48, 0.82)
    text = _text(name)
    chunks, _ = _planned(text, _shape(name))
    found = sg.of_chunks(text, chunks)
    key = cs.new_document_key()
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION)
    payloads = _payloads(rows, key)
    for c, payload in zip(chunks, payloads, strict=True):
        assert payload.get("path", []) == list(c.section_path)
        assert payload.get("speakers", []) == list(c.speakers)
    assert any("path" in p or "speakers" in p for p in payloads)
    assert sg.opened(rows, key, ORG_ID, NS_ID, DOC, VERSION) == found
    for c, row in zip(chunks, rows, strict=True):
        [alone] = sg.opened([row], key, ORG_ID, NS_ID, DOC, VERSION)
        assert (alone.path, alone.speakers) == (c.section_path, c.speakers)


REPEATED = (
    "## Setup\n\nInstall the package and set the token first.\n\n"
    "## Usage\n\nCall the client with the token and read the answer.\n\n"
    "## Setup\n\nA second setup section under the same title.\n"
)


def test_a_segment_keeps_its_headings_level_and_index_so_the_outline_is_mains() -> None:
    """Main's outline takes a section's level from the heading and keeps sibling headings of
    one title apart by their index (`chunking.outline`): each segment seals both, and the
    chunks rebuilt from the opened segments outline as the chunker's chunks do, three
    sections at level 2 here. Its noise label rides the payload too, left out when false."""
    chunks = chunk_document(REPEATED, spec=window_spec(200, 0.82))
    found = sg.of_chunks(REPEATED, chunks, noise=[i == 1 for i in range(len(chunks))])
    key = cs.new_document_key()
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION)
    opened = sg.opened(rows, key, ORG_ID, NS_ID, DOC, VERSION)
    assert opened == found
    rebuilt = [
        Chunk(s.chunk, sg.window_text(opened, i), s.path, s.depth, s.section_idx)
        for i, s in enumerate(opened)
    ]
    expected = chunking.outline(chunks)
    assert chunking.outline(rebuilt) == expected
    sections = [(e["path"], e["depth"]) for e in expected]
    assert sections == [(["Setup"], 2), (["Usage"], 2), (["Setup"], 2)]
    assert [s.noise for s in opened] == [i == 1 for i in range(len(chunks))]
    payloads = _payloads(rows, key)
    assert ["noise" in p for p in payloads] == [s.noise for s in found]
    assert all(p["depth"] == 2 for p in payloads)


def test_an_extracted_blocks_level_is_its_paths_length_and_its_index_0() -> None:
    """A block's chunk row records its path's length as its level and no index
    (`StructuralChunk.meta`), so its segment holds the same."""
    a = extract(_text("prose.md").encode(), "guide.md")
    artifact = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    rendered = render_text(artifact)
    shape = SHAPES["prose.md"]
    spec = window_settings.window_spec(rendered.content, shape, TokenEmbedder(limit=64))
    chunks = structural.chunk_artifact(artifact, spec=spec)
    found = sg.of_blocks(rendered.content, chunks)
    assert any(c.section_path for c in chunks)
    for c, s in zip(chunks, found, strict=True):
        meta = c.meta
        assert (s.depth, s.section_idx) == (meta.get("section_depth", 0), 0)


@pytest.mark.parametrize("name", ["prose.md", "thread.md", "meeting.md"])
def test_the_drain_rebuilds_each_chunks_embedding_input_from_the_rows_its_window_reaches(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segment seals its chunk's embedding context, so the embedding drain, which holds no
    window spec, rebuilds each input the write embedded, and its digest, from the rows its
    window reaches alone (`reach`), found one chunk at a time."""
    set_windows(monkeypatch, 48, 0.82)
    text = _text(name)
    chunks, _ = _planned(text, _shape(name))
    found = sg.of_chunks(text, chunks)
    key = cs.new_document_key()
    contexts = [c.context for c in chunks]
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION, contexts)
    assert [p.get("context", "") for p in _payloads(rows, key)] == contexts
    assert any(contexts)
    opened = {s.chunk: s for s in sg.opened(rows, key, ORG_ID, NS_ID, DOC, VERSION)}
    for i, c in enumerate(chunks):
        held = {i: opened[i]}
        window, past = sg.reach(held, i)
        while past is not None:
            held[past] = opened[past]
            window, past = sg.reach(held, i)
        assert set(held) == {s.chunk for s in window}, i
        written = embedding_text(c.context, c.text)
        assert sg.stored_input(window) == written, i
        assert cs.input_digest(key, sg.stored_input(window)) == cs.input_digest(key, written)


def test_a_row_carries_its_offsets_and_mark_plain_and_its_text_sealed() -> None:
    marks = _hidden(HIDDEN, "The secret passage the original hid.")
    chunks = chunk_document(HIDDEN, spec=window_spec(200, 0.82), apart=marks.ranges())
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    found = sg.of_chunks(HIDDEN, chunks, hidden_text.chunk_marks(ranges, marks.spans), marks.spans)
    key = cs.new_document_key()
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION)
    for s, r in zip(found, rows, strict=True):
        assert set(r) == {
            "chunk",
            "chunk_count",
            "window_start",
            "window_end",
            "text_end",
            "enc",
            "hidden",
            "hidden_reason",
            "hidden_passage",
        }
        assert (r["window_start"], r["window_end"]) == (s.window_start, s.window_end)
        assert r["text_end"] == s.start + len(s.text)
        assert r["chunk_count"] == len(chunks) == s.chunk_count
        assert (r["hidden"], r["hidden_reason"], r["hidden_passage"]) == (
            s.hidden,
            s.hidden_reason,
            s.hidden_passage,
        )
        assert s.text.encode() not in r["enc"]


def test_the_last_rows_text_end_is_the_texts_length_past_a_heading_tail() -> None:
    """Heading lines no window holds sit in the segment before them, so the last window
    ends well short of the text, and the last row's `text_end` still reaches its end."""
    text = "".join(f"body line {i}\n" for i in range(20)) + "# Heading\n" * 50
    found = sg.of_chunks(text, chunk_document(text, spec=window_spec(40, 0.82)))
    rows = sg.seal(found, cs.new_document_key(), ORG_ID, NS_ID, DOC, VERSION)
    assert max(r["window_end"] for r in rows) < len(text) // 2
    assert [r["text_end"] for r in rows] == [*(s.window_start for s in found[1:]), len(text)]


def test_the_hidden_passages_ride_the_payload_of_the_segment_each_starts_in() -> None:
    """A read cuts hidden text by the passages' spans, since text no window holds (a heading
    line) is marked by no chunk: each span is sealed with the segment it starts in, and a
    chunk marked with a passage the spans lack is refused."""
    marks = _hidden(HIDDEN, "The secret passage the original hid.")
    chunks = chunk_document(HIDDEN, spec=window_spec(200, 0.82), apart=marks.ranges())
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    written = hidden_text.chunk_marks(ranges, marks.spans)
    found = sg.of_chunks(HIDDEN, chunks, written, marks.spans)
    [span] = marks.spans
    [holder] = [s for s in found if s.spans]
    assert holder.spans == (span,)
    assert holder.start <= span.start < holder.start + len(holder.text)
    key = cs.new_document_key()
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION)
    assert [p.get("hidden") for p in _payloads(rows, key)].count([span.to_dict()]) == 1
    assert sg.opened(rows, key, ORG_ID, NS_ID, DOC, VERSION) == found
    with pytest.raises(ValueError):
        sg.of_chunks(HIDDEN, chunks, written)


def test_a_segment_opens_only_at_its_own_place() -> None:
    text = NO_HEADINGS
    found = sg.of_chunks(text, chunk_document(text, spec=window_spec(40, 0.82)))
    key = cs.new_document_key()
    rows = sg.seal(found, key, ORG_ID, NS_ID, DOC, VERSION)
    assert len(rows) > 2
    swapped = [{**rows[0], "enc": rows[1]["enc"]}, *rows[1:]]
    with pytest.raises(cs.SealBroken):
        sg.opened(swapped, key, ORG_ID, NS_ID, DOC, VERSION)
    for elsewhere in (
        (ORG_ID, NS_ID + 1, DOC, VERSION),
        (ORG_ID + 1, NS_ID, DOC, VERSION),
        (ORG_ID, NS_ID, cs.doc_address("doc://other"), VERSION),
        (ORG_ID, NS_ID, DOC, VERSION + 1),
    ):
        with pytest.raises(cs.SealBroken):
            sg.opened(rows, key, *elsewhere)
    with pytest.raises(cs.SealBroken):
        sg.opened(rows, cs.new_document_key(), ORG_ID, NS_ID, DOC, VERSION)


def test_a_version_is_whole_with_each_chunk_once_and_a_preview_with_its_first_characters() -> None:
    text = NO_HEADINGS
    found = sg.of_chunks(text, chunk_document(text, spec=window_spec(40, 0.82)))
    n = len(found)
    assert n > 3 and found[0].chunk_count == n
    assert sg.whole(found, n) and sg.whole(found, n, chars=10)
    for short in (found[1:], found[:-1], [found[0], *found[2:]], [*found, found[-1]]):
        assert not sg.whole(short, n)
    assert not sg.whole([found[0], found[0], *found[1:]], n)
    assert not sg.whole([], 0)
    # The chunks from 0 that hold a text's first characters serve a preview of them.
    first = found[:2]
    chars = len(sg.join(first))
    assert sg.whole(first, n, chars=chars) and not sg.whole(first, n, chars=chars + 1)
    assert not sg.whole(first, n)
    # A preview of a version its shard does not hold each chunk of is not served, though
    # the chunks it opens are all there.
    assert not sg.whole(first, n - 1, chars=chars)
    # Rows that disagree on their version's chunk count are not one version.
    assert not sg.whole([found[0], dataclasses.replace(found[1], chunk_count=2)], 2, chars=1)


def test_a_raw_seal_is_the_compressed_json_and_28_bytes_and_keeps_every_character() -> None:
    key = cs.new_document_key()
    at = cs.place("segments", "enc", ORG_ID, NS_ID, DOC, VERSION, 0)
    for text in ("阅览室在二楼。", "a lone \ud800 surrogate", 'quotes " and \\ and \n'):
        payload = {"text": text}
        sealed = cs.seal_bytes(payload, key, at)
        plain = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        assert len(sealed) == len(zlib.compress(plain.encode("utf-8", "surrogatepass"))) + 28
        assert cs.unseal_bytes(sealed, key, at) == payload
    with pytest.raises(cs.SealBroken):
        cs.unseal_bytes(sealed[:20], key, at)


def test_the_document_key_is_the_first_16_bytes_of_the_addresss_sha256() -> None:
    from server.knowledge.domain.sealed_documents import name_key_id

    assert cs.doc_address("doc://guide") == name_key_id("doc://guide").bytes


def test_windows_out_of_order_or_outside_the_text_refuse() -> None:
    with pytest.raises(ValueError):
        sg.split("abc", [])
    with pytest.raises(ValueError):
        sg.split("abcdef", [sg.ChunkWindow(2, 4), sg.ChunkWindow(1, 5)])
    with pytest.raises(ValueError):
        sg.split("abc", [sg.ChunkWindow(0, 4)])


_READS = re.compile(r"\bshard_segments\b")
_SEGMENTS = re.compile(r"knowledge\.domain import\b.*\bsegments\b|domain\.segments\b")


def _naming(pattern: re.Pattern[str]) -> set[str]:
    return {
        str(p.relative_to(ROOT))
        for p in (ROOT / "server").rglob("*.py")
        if pattern.search(p.read_text(encoding="utf-8"))
    }


def test_only_the_content_writer_imports_the_segments_and_the_shard_reads_their_reads() -> None:
    """ClickHouse-only and Loom Lite send no new statement: the server modules that import
    the segment reads (`shard_segments`) are the source documents' shard twin
    (`shard_documents`), the heads' twin of a list refresh's read, which opens a head's
    sealed metadata (`shard_heads`), the knowledge writes' batches, whose restore reads the
    segments it indexes again (`content_documents`), an ingest run's shard write, whose
    hidden-text recheck reads the live version's segments to mark them again
    (`content_ingest`), and a speaker erasure's shard step, which reads the text of the
    heads it rewrites (`content_speaker`), none of which an op or worker reaches until the
    content tier's cutover, the last only under the Postgres authority. They, the content
    writer and the shard reads use `domain.segments`, all under the Postgres authority
    alone: a knowledge write cuts a new version's segments, the writer seals them and joins
    their text for its index and embeddings, its batch takes only the `Segment` type, a
    search's page, get, outline and grep open the segments they read, the embedding drain
    opens the segments of the versions it embeds, the cutover copy cuts and seals the
    segments of the documents it copies from main, and a speaker erasure joins a head's
    segments into the text it rewrites."""
    assert _naming(_READS) == {
        "server/knowledge/app/content_documents.py",
        "server/knowledge/app/content_ingest.py",
        "server/knowledge/app/content_speaker.py",
        "server/knowledge/store/shard_documents.py",
        "server/knowledge/store/shard_heads.py",
    }
    assert _naming(_SEGMENTS) == {
        "server/knowledge/app/content_cutover.py",
        "server/knowledge/app/content_documents.py",
        "server/knowledge/app/content_ingest.py",
        "server/knowledge/app/content_search.py",
        "server/knowledge/app/content_speaker.py",
        "server/knowledge/app/content_writer.py",
        "server/knowledge/app/embed_drain.py",
        "server/knowledge/app/shard_reads.py",
        "server/knowledge/domain/content_batch.py",
        "server/knowledge/domain/content_cutover.py",
        "server/knowledge/domain/shard_reads.py",
        "server/knowledge/store/shard_segments.py",
    }
