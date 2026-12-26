"""A write that quotes pages after its item's text: the chunker cuts at each section's
edges, a chunk inside a section is external text naming its page, the sections are moved
onto the text the secret screen left, the row stores them bound to its own hash, and a
copy that quotes pages is the upload's while the text before them is."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from server.knowledge.app import document_reads, screening, source_worker_turns, writes
from server.knowledge.domain import screen
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.unfurl import Sections, UnfurlMark, append
from server.knowledge.store import chunks as chunks_repo

AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
ITEM = "Release notes for the spring update. See https://docs.example.com/guide for details."
PAGE = "The guide explains each setting in turn."


def _quoted(item: str = ITEM) -> tuple[str, Sections]:
    return append(
        item, [("https://docs.example.com/guide", AT, PAGE)], item_sha256="item", skipped={}
    )


def test_the_chunker_cuts_at_each_section_edge() -> None:
    content, sections = _quoted()
    chunks = writes.chunk_text(content, unfurled=sections)
    (section,) = sections.sections
    for c in chunks:
        a, b = c.char_start, c.char_start + len(c.text)
        assert b <= section.start or a >= section.start, c.text
        assert a >= section.end or b <= section.end, c.text
    marks = writes._chunk_sections(sections, chunks)
    assert marks is not None
    inside = [c.text for c, m in zip(chunks, marks, strict=True) if m is not None]
    assert inside and all(PAGE in t or "Unfurled from" in t for t in inside)
    assert all(ITEM not in t for t in inside)


def _rows(marks: Any) -> list[dict[str, Any]]:
    rows = chunks_repo.build_chunk_rows(
        org="acme",
        namespace="docs",
        source_uri="wiki/notes",
        title="Notes",
        chunks=[Chunk(idx=0, text="item"), Chunk(idx=1, text="> quoted")],
        contexts=["", ""],
        embeddings=[[0.0, 1.0], [1.0, 0.0]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=2,
        now=datetime(2026, 1, 14, 10, 0),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "imported"},
        unfurl=marks,
    )
    return [dict(r) for r in rows]


def test_a_chunk_inside_a_section_is_external_text_that_names_its_page() -> None:
    _, sections = _quoted()
    s = sections.sections[0]
    own, quoted = _rows([None, UnfurlMark(s.url, s.fetched_at)])
    assert own["source_class"] == "imported"
    assert "unfurl" not in json.loads(own["chunk_metadata"])
    assert quoted["source_class"] == "external"
    assert json.loads(quoted["chunk_metadata"])["unfurl"] == {
        "url": "https://docs.example.com/guide",
        "fetched_at": "2026-01-14T09:30:00Z",
    }
    assert [r["source_class"] for r in _rows(None)] == ["imported", "imported"]


def _screened(content: str, edits: screen.Edits) -> screening.Screened:
    return screening.Screened(
        content=edits.apply(content),
        title="Notes",
        description="",
        edits=edits,
        spans=(),
        held=(),
        held_places=(),
        sealed=(),
        masked=len(edits.items),
        tag_runs=0,
        drop_original=bool(edits.items),
    )


def test_sections_move_onto_the_text_the_screen_left() -> None:
    content, sections = _quoted()
    secret_at = content.index("guide explains")
    edits = screen.Edits((screen.Edit(secret_at, secret_at + 5, "[masked-value]"),))
    screened = _screened(content, edits)
    moved = writes.on_screened_text(sections, screened)
    assert moved is not None
    (s,) = moved.sections
    assert screened.content[s.start : s.end].startswith("> Unfurled from")
    assert s.end == len(screened.content)
    assert moved.item_text(screened.content) == ITEM
    assert Sections.from_json(moved.json(row_sha256="r"), screened.content) == moved
    # No edit: the same ranges, bound to the same text.
    same = writes.on_screened_text(sections, _screened(content, screen.Edits()))
    assert same == sections
    assert writes.on_screened_text(None, screened) is None


def test_the_row_stores_its_sections_bound_to_its_own_hash() -> None:
    _, sections = _quoted()
    raw = writes._unfurl_json(sections, {"content_sha256": "row-hash"})  # type: ignore[arg-type]
    assert Sections.item_for(raw, "row-hash") == "item"
    assert writes._unfurl_json(None, {"content_sha256": "row-hash"}) == ""  # type: ignore[arg-type]


def _live(content: str, unfurl_json: str, title: str = "Notes") -> Any:
    return SimpleNamespace(title=title, tags=["t"], content=content, unfurl_json=unfurl_json)


def test_a_copy_that_quotes_pages_holds_an_upload_of_the_same_item_text() -> None:
    content, sections = _quoted()
    live = _live(content, sections.json(row_sha256="r"))
    upload = ("Notes", ITEM, ["t"])
    assert source_worker_turns._holds(live, upload, "item")
    assert not source_worker_turns._holds(live, upload, "another item")
    assert not source_worker_turns._holds(live, ("Notes", ITEM + " edited", ["t"]), "item")
    assert not source_worker_turns._holds(live, ("Other", ITEM, ["t"]), "item")
    # A copy that quotes nothing holds its whole text, as before.
    assert source_worker_turns._holds(_live(ITEM, ""), upload, "item")
    assert not source_worker_turns._holds(_live(content, ""), upload, "item")


def test_an_unchanged_upload_compares_the_hash_its_sections_record() -> None:
    content, _ = _quoted()
    seen = _screened(ITEM, screen.Edits())
    digest = source_worker_turns.item_digest(seen)
    _, sections = append(
        ITEM, [("https://docs.example.com/guide", AT, PAGE)], item_sha256=digest, skipped={}
    )
    held = {
        "searchable": 1,
        "content_sha256": "row-hash",
        "unfurl_json": sections.json(row_sha256="row-hash"),
    }
    assert source_worker_turns.same_content(held, seen)
    # Sections carried onto a row of other text are not the row's: its own hash decides.
    assert not source_worker_turns.same_content({**held, "content_sha256": "edited"}, seen)
    assert source_worker_turns.same_content(
        {"searchable": 1, "content_sha256": digest, "unfurl_json": ""}, seen
    )


def test_a_read_answers_each_section_over_the_text_it_serves() -> None:
    content, sections = _quoted()
    (s,) = sections.sections
    row = SimpleNamespace(content=content, unfurl_json=sections.json(row_sha256="r"))
    out = document_reads._unfurled_out(row, [(0, 8)])  # type: ignore[arg-type]
    assert out is not None
    (shown,) = out.model_dump(mode="json")["sections"]
    assert shown == {
        "url": "https://docs.example.com/guide",
        "fetched_at": "2026-01-14T09:30:00Z",
        "range": {"start": s.start - 8, "end": s.end - 8},
        "source_class": "external",
    }
    bare = SimpleNamespace(content=content, unfurl_json="")
    assert document_reads._unfurled_out(bare, []) is None  # type: ignore[arg-type]


def test_a_section_the_read_leaves_out_whole_is_not_named() -> None:
    content, sections = _quoted()
    (s,) = sections.sections
    row = SimpleNamespace(content=content, unfurl_json=sections.json(row_sha256="r"))
    # Cut whole (a hidden cut, machine text left out): the reader is served none of the page.
    assert document_reads._unfurled_out(row, [(s.start - 2, s.end)]) is None  # type: ignore[arg-type]
    _, skipping = append(
        ITEM,
        [("https://docs.example.com/guide", AT, PAGE)],
        item_sha256="item",
        skipped={"failed": 1},
    )
    counted = SimpleNamespace(content=content, unfurl_json=skipping.json(row_sha256="r"))
    out = document_reads._unfurled_out(counted, [(s.start, s.end)])  # type: ignore[arg-type]
    assert out is not None
    assert (out.sections, out.skipped) == ([], {"failed": 1})
