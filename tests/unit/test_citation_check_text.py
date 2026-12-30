"""knowledge.citations.check on a draft: the citations found by shape, and the state and
reason each answers, against a recording stand-in for ClickHouse and memory.get."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from pydantic import ValidationError as PydanticValidationError

from server.assistant.domain.citations import QUOTE_PARSE_CHARS
from server.core import instances, label_scope, request_work
from server.core.ch import sequential_reads_active
from server.core.errors import ValidationError
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns
from server.core.read_envelope import ReplyBudget, bind_budget
from server.identity.app import history_policy, policy_gate
from server.identity.store import policy as policy_repo
from server.knowledge.api.models_citations import (
    MAX_CITATIONS,
    MAX_DRAFT_CHARS,
    CitationRef,
    KnowledgeCitationsCheckInput,
    TextCitation,
)
from server.knowledge.app import citations as app
from server.knowledge.app import draft_citations as checker
from server.knowledge.domain.citations import CITATION_STATES, compared_text
from server.knowledge.domain.draft_citations import MAX_REF_CHARS, extract
from server.knowledge.store import pg_documents
from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput
from server.memory.app import exposure_ledger, past_time
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import MEMORY
from server.memory.store import read_receipts as receipts_store
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.test_citation_check import (
    HEADS_SQL,
    LABELLED,
    NS,
    ORG,
    OTHER,
    SHADOW,
    TEXT,
    TEXT_SQL,
    Documents,
    _labelled,
    _postgres,
    _shadow_scope,
)
from tests.unit.test_past_time_read import INSTANTS, NOW, _bounds, _head, _judge, _row

LINK_SQL = "SELECT source_link, source_uri"
# The read of the label columns of heads found without them.
REACH_SQL = "SELECT source_uri, version, label_set_id, reach_removed"
# Twenty characters and more once folded, as a quote must be.
QUOTE = "the sweep keeps every pinned row"


# ---- finding the citations --------------------------------------------------------


def _found(text: str) -> list[tuple[str, str, str]]:
    """(kind, what the span covers, ref) of each citation `text` holds."""
    return [(c.kind, text[c.start : c.end], c.ref) for c in extract(text)]


def test_markers_with_and_without_quotes_are_found_in_text_order() -> None:
    text = (
        'See [doc:guides/a.md § Setup | "run the installer as an admin"] then '
        "[memory:ops@acme.example@v12] and [live:0123456789ab], "
        '[doc:guides/b.md, revision 3 | "keep every pinned row always"].'
    )
    found = extract(text)
    assert [(c.kind, c.ref, c.quote) for c in found] == [
        ("doc", "guides/a.md", "run the installer as an admin"),
        ("memory", "ops@acme.example", ""),
        ("live", "0123456789ab", ""),
        ("doc", "guides/b.md", "keep every pinned row always"),
    ]
    assert found[0].section == ("Setup",)
    assert (found[1].version, found[3].revision, found[0].revision) == ("12", "3", "")
    # Offsets are exact: each span is the marker as written.
    assert [text[c.start : c.end] for c in found] == [
        '[doc:guides/a.md § Setup | "run the installer as an admin"]',
        "[memory:ops@acme.example@v12]",
        "[live:0123456789ab]",
        '[doc:guides/b.md, revision 3 | "keep every pinned row always"]',
    ]


def test_bare_links_are_found_trimmed_and_once() -> None:
    text = (
        "Read https://docs.example.com/retention. Then [the guide](https://example.com/g) "
        "and <https://example.com/a?b=1>; https://docs.example.com/retention again, "
        "[doc:https://example.com/kept] and https://"
    )
    assert _found(text) == [
        ("link", "https://docs.example.com/retention", "https://docs.example.com/retention"),
        ("link", "https://example.com/g", "https://example.com/g"),
        ("link", "https://example.com/a?b=1", "https://example.com/a?b=1"),
        # A link inside a marker is the marker's address, not a second citation.
        ("doc", "[doc:https://example.com/kept]", "https://example.com/kept"),
    ]


@pytest.mark.parametrize(
    "written",
    [
        "see `LINK` here",
        "see **LINK** here",
        "see *LINK*, then",
        "see _LINK_ here",
        "see ~~LINK~~.",
        "“LINK”, then",
        "«LINK»",
        "LINK。",
        "LINK，next",
        "（LINK）",
        "LINK|next",
        "LINK{x}",
        "LINK^2",
        "LINK\\x",
    ],
)
def test_a_link_in_code_emphasis_or_prose_marks_reads_as_the_bare_address(written: str) -> None:
    """A backtick, a character no URL holds, a typographic quote and full-width
    punctuation end a link; emphasis marks after it are trimmed with the punctuation."""
    text = written.replace("LINK", "https://example.com/page")
    [link] = extract(text)
    assert link.ref == "https://example.com/page" == text[link.start : link.end]


def test_a_link_cut_at_a_parenthesis_keeps_its_last_marks() -> None:
    """A link that runs into `(` is cut inside its path: read as written up to it, so it
    names no shorter address than the one it was cut to."""
    text = "See https://example.com/wiki/Retention_(policy) and https://example.com/a.(b)."
    assert [c.ref for c in extract(text)] == [
        "https://example.com/wiki/Retention_",
        "https://example.com/a.",
    ]


def test_offsets_count_code_points() -> None:
    text = "Déploiement \U0001f680 https://example.com/x"
    [link] = extract(text)
    assert (link.start, link.end) == (14, 35) and text[link.start : link.end] == link.ref


def test_other_kinds_and_a_link_in_a_sql_block() -> None:
    text = (
        "[help:features/knowledge.md § Checking a quote] [code:server/main.py:12]\n"
        "```sql\nSELECT 1 -- https://example.com/in-sql\n```"
    )
    assert [(c.kind, c.ref) for c in extract(text)] == [
        ("help", "features/knowledge.md"),
        ("code", "server/main.py"),
        ("sql", ""),
    ]


def test_the_longest_ref_of_each_kind_fits_the_wire_bound() -> None:
    """A link takes at most 2,048 characters after its scheme, and a marker's address or
    path at most 2,048, so no ref passes the bound `TextCitation.ref` carries."""
    text = (
        f"https://example.com/{'a' * 3000} [doc:{'d' * 2048}] [code:{'c' * 2048}:3] "
        f"[memory:{'m' * 1024}@v1] [help:{'h' * 512}]"
    )
    refs = [c.ref for c in extract(text)]
    assert [len(ref) for ref in refs] == [MAX_REF_CHARS, 2048, 2048, 1024, 512]
    assert TextCitation(kind="link", start=0, end=1, ref=refs[0], state="resolved")
    with pytest.raises(PydanticValidationError):
        TextCitation(kind="link", start=0, end=1, ref=refs[0] + "a", state="resolved")


def test_a_marker_inside_an_unclosed_one_is_read_on_its_own() -> None:
    """An address, path or section holds no `[` and a memory key no `[memory:`, so an
    unclosed marker ends where the next one starts."""
    text = "[doc:notes [doc:b.md] [memory:k [memory:j@v2] [code:a [code:c.py:3]"
    assert _found(text) == [
        ("doc", "[doc:b.md]", "b.md"),
        ("memory", "[memory:j@v2]", "j"),
        ("code", "[code:c.py:3]", "c.py"),
    ]


def test_a_marker_whose_quote_does_not_parse_names_no_source() -> None:
    """A quote holding a double quote, or past the parse bound, is no quote, and an
    address or a section never runs on into the `| "` that opens one: the marker is no
    citation, and a link it holds reads as a bare link. A help marker takes no quote."""
    long = "w" * (QUOTE_PARSE_CHARS + 1)
    for text in (
        '[doc:a.md | "the flag "strict" must be set"]',
        f'[doc:a.md | "{long}"]',
        '[doc:a.md § Setup | "the flag "strict" must be set"]',
        '[help:guides/tokens.md § Setup | "mint one from the admin page"]',
    ):
        assert _found(text) == [], text
    link = "https://docs.example.com/a"
    assert _found(f'[doc:{link} | "the "x" flag"]') == [("link", link, link)]


@pytest.mark.parametrize(
    "start",
    ["[help:", "[help:a § ", "[code:", "[code:a:1", "[doc:", "[doc:a § ", '[doc:a | "']
    + ["[memory:", "[memory:a@v1", "```sql\nx"],
)
def test_a_draft_of_unclosed_markers_is_read_quickly(start: str) -> None:
    """A draft at the bound that repeats one marker's start and never closes it: each
    scan stops where the next start is, so it reads in linear time, not in the
    seconds a scan to the end of the text from every start would take."""
    text = (start * (MAX_DRAFT_CHARS // len(start) + 1))[:MAX_DRAFT_CHARS]
    began = time.perf_counter()
    extract(text)
    assert time.perf_counter() - began < 0.5


@pytest.mark.parametrize(
    "start",
    ["[doc:a", "[doc:a §", "[doc:a § b", "[doc:a, revision", '[doc:a | "', "[help:a §"]
    + ["[help:a § b", "[memory:a@v1", '[memory:a@v1 | "', "[live:0123456789ab"],
)
@pytest.mark.parametrize("blank", [" ", "\n"])
def test_a_marker_start_before_a_run_of_whitespace_is_read_quickly(start: str, blank: str) -> None:
    """A marker start and whitespace to the bound: a run is taken whole, never split
    between two repeats and retried at every split, so it reads in linear time."""
    text = start + blank * (MAX_DRAFT_CHARS - len(start))
    began = time.perf_counter()
    extract(text)
    assert time.perf_counter() - began < 0.5


def test_a_long_run_of_whitespace_between_a_markers_parts_still_reads() -> None:
    gap = " " * 40
    text = (
        f'[doc:a.md{gap}§{gap}Setup{gap},{gap}revision{gap}2{gap}|{gap}"{QUOTE}"{gap}] '
        f"[help:b.md{gap}§{gap}Notes{gap}] [memory:k@v3{gap}]"
    )
    assert [(c.kind, c.ref, c.section, c.revision, c.quote) for c in extract(text)] == [
        ("doc", "a.md", ("Setup",), "2", QUOTE),
        ("help", "b.md", ("Notes",), "", ""),
        ("memory", "k", (), "", ""),
    ]


# ---- the handler ------------------------------------------------------------------


def _input(**body: Any) -> KnowledgeCitationsCheckInput:
    return KnowledgeCitationsCheckInput.model_validate({"org": ORG, "namespace": NS, **body})


async def _check(text: str, **body: Any) -> list[tuple[str, str, str]]:
    """(ref, state, reason) of each citation of `text`, after the output's own rules."""
    out = await app.handle_knowledge_citations_check(_input(text=text, **body))
    assert out.citations == [] and out.note == checker.TEXT_NOTE
    assert set(out.verdict_counts) == {"found", "not_in_cited_revision", "unchecked"}
    assert not any(out.verdict_counts.values())
    assert list(out.state_counts) == list(CITATION_STATES)
    assert sum(out.state_counts.values()) == len(out.text_citations)
    assert all(
        bool(c.reason) == (c.state == "unresolved" or c.state == "stale")
        for c in out.text_citations
    )
    return [(c.ref, c.state, c.reason) for c in out.text_citations]


@pytest.fixture
def docs() -> Documents:
    return Documents()


def _links(
    ch: RecordingCH, by_link: dict[str, list[str]], sequential: list[bool] | None = None
) -> RecordingCH:
    """Answer the lookup by source link from `by_link`, at most four documents a link,
    each at the version `Documents.put` gives revision 1. `sequential` collects whether
    each lookup ran with sequential consistency."""

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sequential is not None:
            sequential.append(sequential_reads_active())
        return [
            {"source_link": link, "source_uri": uri, "version": 10}
            for link in params["links"]
            for uri in by_link.get(link, [])[:4]
        ]

    return ch.on(LINK_SQL, rows)


async def test_both_or_neither_form_is_refused_before_any_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    cite = {"ref": {"key": "doc", "version": 1}, "quote": "keeps every pinned row"}
    for body in ({}, {"text": "  \n "}, {"citations": [cite], "text": "[doc:a.md]"}):
        with pytest.raises(ValidationError) as e:
            await app.handle_knowledge_citations_check(_input(**body))
        assert e.value.status_code == 422 and e.value.extra == {"reason": "citations_or_text"}
    assert ch.calls == []


async def test_past_the_bound_citations_are_counted_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    out = await app.handle_knowledge_citations_check(
        _input(text=" ".join(["[help:features/knowledge.md]"] * (MAX_CITATIONS + 1)))
    )
    assert len(out.text_citations) == MAX_CITATIONS
    assert out.text_citations_over_limit == 1
    assert out.state_counts == {
        "resolved": 0,
        "unresolved": MAX_CITATIONS,
        "stale": 0,
        "quote_not_found": 0,
    }
    assert out.reason_counts == {"kind_not_checked": MAX_CITATIONS}
    assert ch.calls == []


async def test_what_the_citation_alone_decides_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live result is not kept, a help, code or sql citation is not checked here, a
    chunk keeps no version history, and a quote outside 20 to 600 folded characters is
    refused, all before any read."""
    ch = RecordingCH().install(monkeypatch)
    text = (
        "[live:0123456789ab] [help:features/knowledge.md] [code:server/main.py:3] "
        '[memory:chunk:s1:2@v5] [doc:a.md | "nineteen characters"] '
        f'[memory:k@v1 | "{"x" * 601}"]\n```sql\nSELECT 1\n```'
    )
    assert await _check(text) == [
        ("0123456789ab", "unresolved", "live_not_retained"),
        ("features/knowledge.md", "unresolved", "kind_not_checked"),
        ("server/main.py", "unresolved", "kind_not_checked"),
        ("chunk:s1:2", "unresolved", "kind_not_checked"),
        ("a.md", "unresolved", "quote_length"),
        ("k", "unresolved", "quote_length"),
        ("", "unresolved", "kind_not_checked"),
    ]
    assert ch.calls == []


async def test_documents_resolve_go_stale_or_go_missing(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cited address that holds a live document resolves; one whose written revision is
    not the live one is stale; one that holds nothing is missing. One head read, no text
    read and no lookup by link."""
    docs.put("guides/a.md")
    docs.put("guides/b.md", revision=2)
    ch = docs.install(monkeypatch)
    text = "[doc:guides/a.md] [doc:guides/b.md, revision 1] [doc:guides/b.md, revision 2] [doc:gone.md]"
    assert await _check(text) == [
        ("guides/a.md", "resolved", ""),
        ("guides/b.md", "stale", "superseded"),
        ("guides/b.md", "resolved", ""),
        ("gone.md", "unresolved", "missing"),
    ]
    [heads] = ch.statements(HEADS_SQL)
    assert heads.params["uris"] == ["guides/a.md", "guides/b.md", "gone.md"]
    assert ch.statements(TEXT_SQL) == [] and ch.statements(LINK_SQL) == []


async def test_a_document_revision_no_row_carries_reads_nothing(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision written in digits other than ASCII ones, or of 2**64 or more, names
    nothing, as a memory version does: it answers as one never written, with no read,
    though the address holds revision 1."""
    docs.put("guides/a.md")
    ch = docs.install(monkeypatch)
    text = f"[doc:guides/a.md, revision \u0661] [doc:guides/a.md, revision {2**64}]"
    assert await _check(text) == [
        ("guides/a.md", "unresolved", "missing"),
        ("guides/a.md", "unresolved", "missing"),
    ]
    assert ch.statements(HEADS_SQL) == []


async def test_a_quote_is_compared_folded_against_the_live_text(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quote that differs from the text only in case, markup and spacing resolves; with
    one word changed it is not found. Both are compared in one check of one text read."""
    docs.put("doc")
    ch = docs.install(monkeypatch)
    text = (
        '[doc:doc | "THE SWEEP KEEPS EVERY PINNED ROW"] '
        '[doc:doc | "the sweep **keeps**  every pinned row"] '
        '[doc:doc | "the sweep keeps every locked row"] '
        f'[doc:doc, revision 1 | "{QUOTE}"]'
    )
    assert await _check(text) == [
        ("doc", "resolved", ""),
        ("doc", "resolved", ""),
        ("doc", "quote_not_found", ""),
        ("doc", "resolved", ""),
    ]
    assert len(ch.statements(TEXT_SQL)) == 1


async def test_a_quote_copied_from_a_json_read_is_compared_as_the_text_it_encodes(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quote copied out of a read's JSON, where a line break is `\\n`, is compared as the
    text it encodes too, in a document's text and in a memory value, as an assistant
    answer's quote is."""
    docs.put("doc")
    docs.install(monkeypatch)
    value = "Retention rules:\nthe sweep keeps\nevery pinned row."
    held = MemoryGetOutput(found=True, verdict="value", since="current", value=value)
    monkeypatch.setattr(checker, "_memory_get", _memory([], {"k": held}))
    text = (
        r'[doc:doc | "Retention:\n  the sweep keeps every pinned"] '
        r'[memory:k@v1 | "rules:\nthe sweep keeps\nevery pinned"] '
        r'[memory:k@v1 | "rules:\nthe sweep drops\nevery pinned"]'
    )
    assert await _check(text) == [
        ("doc", "resolved", ""),
        ("k", "resolved", ""),
        ("k", "quote_not_found", ""),
    ]


async def test_a_draft_is_priced_as_its_own_shape(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft check that reads memory is the `draft` shape whatever its reads noted: a
    memory read notes a shape of its own and a comparison past one document's bound of
    text the `bulk` one, and the draft's budget prices both."""
    docs.put("half", text_bytes=app.MAX_DOCUMENT_BYTES // 2)
    docs.put("other-half", text_bytes=app.MAX_DOCUMENT_BYTES // 2 + 1)
    docs.install(monkeypatch)
    held = MemoryGetOutput(found=True, verdict="value", since="current", value=QUOTE)

    async def audited_get(input: MemoryGetInput) -> MemoryGetOutput:
        note_budget_shape("audited")
        return held

    monkeypatch.setattr(checker, "_memory_get", audited_get)
    note_budget_shape("")
    await _check(f'[doc:half | "{QUOTE}"] [doc:other-half | "{QUOTE}"] [memory:k@v1]')
    assert current_budget_shape() == checker.DRAFT_SHAPE
    priced = OP_SHAPE_BUDGETS_P99_MS["knowledge.citations.check"]
    assert priced[checker.DRAFT_SHAPE] > priced[app.BULK_SHAPE]


async def test_a_draft_that_reads_no_memory_and_no_link_keeps_the_structured_shapes(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft of document citations and unchecked markers costs what a structured check
    of its documents costs: it keeps the shape its comparison noted, `bulk` past one
    document's bound of text and none below it. A lookup by source link prices it as a
    draft."""
    docs.put("half", text_bytes=app.MAX_DOCUMENT_BYTES // 2)
    docs.put("other-half", text_bytes=app.MAX_DOCUMENT_BYTES // 2 + 1)
    _links(docs.install(monkeypatch), {})
    for text, shape in (
        (f'[doc:half | "{QUOTE}"] [doc:other-half | "{QUOTE}"]', app.BULK_SHAPE),
        (f'[doc:half | "{QUOTE}"] [help:features/knowledge.md] [live:0123456789ab]', ""),
        ("[doc:half] https://example.com/page", checker.DRAFT_SHAPE),
    ):
        note_budget_shape("")
        await _check(text)
        assert current_budget_shape() == shape, text


def test_the_structured_form_keeps_its_exact_match() -> None:
    """Folding is the draft's alone: a quote in another case is not found by the
    structured form's matcher."""
    ref = CitationRef(key="doc", version=1)
    citing = [app._Pending(0, ref, compared_text("THE SWEEP KEEPS EVERY PINNED ROW"), "")]
    assert app._verdicts(citing, TEXT, 1)[0].verdict == "not_in_cited_revision"
    assert app._verdicts(citing, TEXT, 1, folded=True)[0].verdict == "found"
    assert app._verdicts(citing, TEXT, 1, folded=True)[0].recheck == ""


async def test_a_link_that_is_an_address_resolves_with_no_lookup_by_link(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs.put("https://example.com/page")
    ch = docs.install(monkeypatch)
    assert await _check("See https://example.com/page.") == [
        ("https://example.com/page", "resolved", "")
    ]
    assert ch.statements(LINK_SQL) == []


async def test_a_link_resolves_through_the_document_that_carries_it(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link no address answers is looked up by the documents' source links, and a
    candidate resolves it only once the head read confirms it; the lookup reads the
    namespace with no FINAL and keys its FINAL read by the addresses it matched."""
    docs.put("wiki/page-1")
    sequential: list[bool] = []
    ch = _links(
        docs.install(monkeypatch),
        {"https://example.com/a": ["wiki/page-1"], "https://example.com/b": ["wiki/deleted"]},
        sequential,
    )
    text = "https://example.com/a https://example.com/b https://example.com/c"
    assert await _check(text) == [
        ("https://example.com/a", "resolved", ""),
        ("https://example.com/b", "unresolved", "missing"),
        ("https://example.com/c", "unresolved", "missing"),
    ]
    [lookup] = ch.statements(LINK_SQL)
    assert lookup.params["links"] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]
    assert lookup.params["n"] == 12
    outer, inner = lookup.sql.split("(SELECT", 1)
    inner = inner.split("AND superseded_at", 1)[0]
    assert "FINAL" not in inner and "source_link IN {links:Array(String)}" in inner
    assert "FROM loom.documents FINAL" in outer
    assert "AND source_uri IN (SELECT source_uri FROM loom.documents" in lookup.sql
    assert "LIMIT 4 BY source_link" in lookup.sql
    # The candidates' heads are read after the addresses', and confirm one of them.
    assert [s.params["uris"] for s in ch.statements(HEADS_SQL)] == [
        ["https://example.com/a", "https://example.com/b", "https://example.com/c"],
        ["wiki/page-1", "wiki/deleted"],
    ]
    # Under the ClickHouse authority the lookup sees the caller's own write on any replica.
    assert sequential == [True] and not sequential_reads_active()


async def test_under_the_postgres_authority_a_newer_head_answers_for_its_documents_link(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup reads ClickHouse without sequential consistency, as the head read does
    under the Postgres authority, and a document's head newer than the row it found
    answers for the document's link: a document relinked by a commit ClickHouse does
    not hold yet no longer resolves its old link. A head at the row's version leaves the
    row's answer, and a document with no head is answered by its row."""
    for uri in ("wiki/moved", "wiki/kept", "wiki/headless"):
        docs.put(uri)
    sequential: list[bool] = []
    ch = _links(
        docs.install(monkeypatch),
        {
            "https://example.com/old": ["wiki/moved"],
            "https://example.com/kept": ["wiki/kept"],
            "https://example.com/headless": ["wiki/headless"],
        },
        sequential,
    )

    def head(uri: str, version: int, link: str) -> pg_documents.Head:
        row = {
            **docs.texts[(NS, uri)],
            "version": version,
            "metadata": json.dumps({"source_link": link}),
        }
        return pg_documents.Head(row, owed=version > 10)

    postgres = _postgres(
        monkeypatch,
        {
            (NS, "wiki/moved"): head("wiki/moved", 20, "https://example.com/new"),
            (NS, "wiki/kept"): head("wiki/kept", 10, "https://example.com/elsewhere"),
        },
    )
    text = "https://example.com/old https://example.com/kept https://example.com/headless"
    assert await _check(text) == [
        ("https://example.com/old", "unresolved", "missing"),
        ("https://example.com/kept", "resolved", ""),
        ("https://example.com/headless", "resolved", ""),
    ]
    assert len(ch.statements(LINK_SQL)) == 1 and sequential == [False]
    # The heads served at the addresses, the candidates' links, then the candidates' heads.
    assert [read for read, _ in postgres] == ["heads", "heads", "heads"]


async def test_the_lookup_by_link_carries_its_row_bound(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_citation_link_rows_read", 300_000)
    ch = _links(docs.install(monkeypatch), {})
    await _check("https://example.com/a")
    [lookup] = ch.statements(LINK_SQL)
    assert lookup.settings == {"max_rows_to_read": 300_000, "read_overflow_mode": "throw"}


async def test_a_lookup_past_its_row_bound_leaves_unmatched_links_over_budget(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs.put("https://example.com/page")
    docs.put("guides/a.md")
    ch = docs.install(monkeypatch)

    def overflow(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Limit for rows (controlled by 'max_rows_to_read' setting)", 158)

    ch.on(LINK_SQL, overflow)
    text = "https://example.com/page https://example.com/other [doc:guides/a.md]"
    assert await _check(text) == [
        ("https://example.com/page", "resolved", ""),
        ("https://example.com/other", "unresolved", "over_budget"),
        ("guides/a.md", "resolved", ""),
    ]


async def test_another_lookup_error_fails_the_request(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = docs.install(monkeypatch)

    def broken(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Table loom.documents does not exist", 60)

    ch.on(LINK_SQL, broken)
    with pytest.raises(DatabaseError, match="does not exist"):
        await _check("https://example.com/a")


async def test_a_withheld_copy_answers_as_an_address_that_holds_nothing(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy of a source nobody verified within the bound is cited, or carries the cited
    link: both answer `missing`, as an address never written does, and no head read
    names the copy."""
    from tests.unit.withheld_copies import withhold

    uri = withhold(ORG, NS)
    docs.put(uri)
    ch = _links(docs.install(monkeypatch), {"https://example.com/copied": [uri]})
    assert await _check(f"[doc:{uri}] https://example.com/copied [doc:absent]") == [
        (uri, "unresolved", "missing"),
        ("https://example.com/copied", "unresolved", "missing"),
        ("absent", "unresolved", "missing"),
    ]
    assert all(uri not in s.params["uris"] for s in ch.statements(HEADS_SQL))


async def test_a_document_the_label_scope_leaves_out_answers_missing(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document carrying a removal the request does not hold answers as an address
    never written, cited or carrying the cited link; the lookup by link takes the label
    condition, and the heads are judged on the label columns the head read selects, with
    no read of the label columns apart."""
    entry = "finance#0:default_label"
    hiding = LabelScope(targets=(NS,), unheld={NS: (entry,)})

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(hiding, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    for uri in ("guides/open.md", "guides/hidden.md", "wiki/hidden-page"):
        docs.put(uri)
    for uri in ("guides/hidden.md", "wiki/hidden-page"):
        docs.heads[(NS, uri)]["reach_removed"] = [entry]

    ch = _links(
        docs.install(monkeypatch),
        {
            "https://example.com/h": ["wiki/hidden-page"],
            "https://example.com/o": ["guides/open.md"],
        },
    )
    text = (
        f'[doc:guides/open.md] [doc:guides/hidden.md] [doc:guides/hidden.md | "{QUOTE}"] '
        "https://example.com/h https://example.com/o"
    )
    assert await _check(text) == [
        ("guides/open.md", "resolved", ""),
        ("guides/hidden.md", "unresolved", "missing"),
        ("guides/hidden.md", "unresolved", "missing"),
        ("https://example.com/h", "unresolved", "missing"),
        ("https://example.com/o", "resolved", ""),
    ]
    [lookup] = ch.statements(LINK_SQL)
    assert "NOT hasAny(reach_removed, {ls_u0:Array(String)})" in lookup.sql
    assert "namespace IN {lk_n:Array(String)}" in lookup.sql and "{ns:String}" not in lookup.sql
    assert (lookup.params["ls_u0"], lookup.params["lk_n"]) == ([entry], [NS])
    assert [s.params["uris"] for s in ch.statements(HEADS_SQL)] == [
        ["guides/open.md", "guides/hidden.md", "https://example.com/h", "https://example.com/o"],
        ["wiki/hidden-page"],
    ]
    assert ch.statements(REACH_SQL) == [] and ch.statements(TEXT_SQL) == []


async def test_a_labelled_document_stored_in_the_shadow_resolves(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a draft's document citations are read in the namespace alone: a document
    a labelled write stored in the derived shadow, which `knowledge.get` serves the
    caller, reads `missing`. It resolves at its revision, goes stale at an earlier one, and
    a quote of it is compared on its text in the shadow."""
    _labelled(docs)
    _shadow_scope(monkeypatch, LABELLED)
    ch = docs.install(monkeypatch)
    text = f'[doc:doc, revision 2] [doc:doc, revision 1] [doc:doc | "{QUOTE}"]'
    assert await _check(text) == [
        ("doc", "resolved", ""),
        ("doc", "stale", "superseded"),
        ("doc", "resolved", ""),
    ]
    assert {s.params["ns"] for s in ch.statements(TEXT_SQL)} == {SHADOW}


@pytest.mark.parametrize("readable", [LABELLED, OTHER], ids=["served", "hidden"])
async def test_a_draft_that_reads_a_memory_records_the_shadow_documents_set(
    docs: Documents, monkeypatch: pytest.MonkeyPatch, readable: int
) -> None:
    """Fails when a draft that resolves a labelled document from the shadow and reads a
    memory leaves the document's set off the run's record: the memory read notes its row,
    so the record takes the sets of the noted rows alone (`run_reads`), and the document
    must be noted with its own, the head resolved and the row a quote is compared on. A
    document the scope hides is missing and records nothing."""
    _labelled(docs)
    _shadow_scope(monkeypatch, readable)
    docs.install(monkeypatch)
    held = MemoryGetOutput(found=True, verdict="value", since="current", value=QUOTE)
    remembered = _memory([], {"k": held})

    async def get(input: MemoryGetInput) -> MemoryGetOutput:
        # As memory.get notes the row it serves (`read_receipts.note_row`).
        request_work.note_served_row(NS, label_set_id=0, reach_removed=[])
        return await remembered(input)

    monkeypatch.setattr(checker, "_memory_get", get)
    with request_work.collect_served() as served:
        answers = await _check(f'[doc:doc, revision 2] [doc:doc | "{QUOTE}"] [memory:k@v1]')
    if readable == LABELLED:
        assert answers == [("doc", "resolved", "")] * 2 + [("k", "resolved", "")]
        assert served.label_sets == {(SHADOW, LABELLED)}
    else:
        assert answers == [("doc", "unresolved", "missing")] * 2 + [("k", "resolved", "")]
        assert served.label_sets == set()
    assert served.namespaces == {NS}


async def test_a_shadow_document_the_scope_does_not_admit_is_missing_as_an_absent_one(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document stored in the shadow under a set the caller does not read is missing, as
    an address that holds nothing is, with the same statements in the same order."""
    _shadow_scope(monkeypatch, OTHER)
    ch = docs.install(monkeypatch)
    text = f'[doc:doc, revision 2] [doc:doc | "{QUOTE}"]'
    absent = await _check(text)
    asked = [(s.sql, s.params) for s in ch.calls]
    ch.calls.clear()
    _labelled(docs)
    assert await _check(text) == absent == [("doc", "unresolved", "missing")] * 2
    assert [(s.sql, s.params) for s in ch.calls] == asked


def _memory(reads: list[MemoryGetInput], answers: dict[str, MemoryGetOutput]) -> Any:
    async def get(input: MemoryGetInput) -> MemoryGetOutput:
        reads.append(input)
        return answers[input.memory_key]

    return get


async def test_each_memory_answer_maps_to_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each answer memory.get gives for the cited version, and the state and reason it
    reads as; each key's version is read once, under any agent of the request's user."""
    value = MemoryGetOutput(found=True, verdict="value", since="current", value=QUOTE)
    answers = {
        "absent": MemoryGetOutput(found=False, verdict="no_recorded_assertion"),
        "refused": MemoryGetOutput(found=True, verdict="value", withheld="refused"),
        "redacted": MemoryGetOutput(found=True, verdict="redacted"),
        "withdrawn": MemoryGetOutput(found=False, verdict="withdrawn"),
        "not_retained": MemoryGetOutput(found=False, verdict="not_retained"),
        "pending": MemoryGetOutput(found=False, verdict="pending"),
        "current": value,
        "changed": value.model_copy(update={"since": "changed"}),
        "deleted": value.model_copy(update={"since": "deleted"}),
        "object": value.model_copy(update={"value": {"rule": QUOTE}}),
    }
    reads: list[MemoryGetInput] = []
    monkeypatch.setattr(checker, "_memory_get", _memory(reads, answers))
    text = " ".join(f"[memory:{key}@v7]" for key in answers) + (
        f' [memory:current@v7 | "{QUOTE.upper()}"]'
        ' [memory:current@v7 | "the sweep drops every pinned row"]'
        ' [memory:changed@v7 | "the sweep drops every pinned row"]'
        f' [memory:object@v7 | "{QUOTE}"]'
    )
    assert await _check(text, user_id="ada", session_id="s1") == [
        ("absent", "unresolved", "missing"),
        ("refused", "unresolved", "withheld"),
        ("redacted", "unresolved", "redacted"),
        ("withdrawn", "unresolved", "withdrawn"),
        ("not_retained", "unresolved", "not_retained"),
        ("pending", "unresolved", "pending"),
        ("current", "resolved", ""),
        ("changed", "stale", "changed"),
        ("deleted", "stale", "deleted"),
        ("object", "resolved", ""),
        ("current", "resolved", ""),
        ("current", "quote_not_found", ""),
        ("changed", "quote_not_found", ""),
        ("object", "resolved", ""),
    ]
    assert [r.memory_key for r in reads] == list(answers)
    assert {(r.org, r.namespace, r.agent, r.user_id, r.session_id) for r in reads} == {
        (ORG, NS, "-", "ada", "s1")
    }
    assert {r.version for r in reads} == {7}


async def test_a_memory_version_is_folded_once_for_all_its_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version that several quotes cite is read once and its value folded once, off the
    event loop; a version no quote cites is not folded."""
    value = MemoryGetOutput(found=True, verdict="value", since="current", value=QUOTE)
    reads: list[MemoryGetInput] = []
    monkeypatch.setattr(checker, "_memory_get", _memory(reads, {"k": value, "bare": value}))
    folds: list[tuple[object, int]] = []
    fold = checker._folded

    def counted(v: object) -> str:
        folds.append((v, threading.get_ident()))
        return fold(v)

    monkeypatch.setattr(checker, "_folded", counted)
    text = (
        f'[memory:k@v7 | "{QUOTE}"] [memory:k@v7 | "the sweep drops every pinned row"] '
        f'[memory:k@v7 | "{QUOTE.upper()}"] [memory:k@v7] [memory:bare@v7]'
    )
    assert await _check(text) == [
        ("k", "resolved", ""),
        ("k", "quote_not_found", ""),
        ("k", "resolved", ""),
        ("k", "resolved", ""),
        ("bare", "resolved", ""),
    ]
    assert [r.memory_key for r in reads] == ["k", "bare"]
    [(folded, thread)] = folds
    assert folded == QUOTE and thread != threading.get_ident()


async def test_a_memory_version_memory_get_refuses_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version of 2**64 or more, or written in digits other than ASCII ones, names
    nothing: it answers as one never written, with no read."""
    reads: list[MemoryGetInput] = []
    monkeypatch.setattr(checker, "_memory_get", _memory(reads, {}))
    assert await _check(f"[memory:k@v{2**64}] [memory:k@v\u0661\u0662]") == [
        ("k", "unresolved", "missing"),
        ("k", "unresolved", "missing"),
    ]
    assert reads == []


async def test_a_memory_version_stamped_after_now_answers_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.get refuses a version stamped after now, past the clock margin, before any
    read: the citation names nothing yet, and the draft's other citations still answer."""

    async def read_keys(*_a: Any, **_k: Any) -> past_time.PastRead:
        raise AssertionError("a version stamped after now is read")

    monkeypatch.setattr(past_time, "read_keys", read_keys)
    monkeypatch.setattr(past_time, "utc_now", lambda: NOW)
    later = record_bound_ns(NOW + timedelta(days=3 * 365))
    assert await _check(f"[memory:k@v{later}] [help:a.md]") == [
        ("k", "unresolved", "missing"),
        ("a.md", "unresolved", "kind_not_checked"),
    ]


async def test_a_memory_citation_leaves_the_receipt_and_the_exposure_row_of_a_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cited version is read through memory.get's handler and its receipt wrapper:
    the read queues the version's receipt and the key's exposure row as memory.get's
    does, at once with no reply budget, and under one once the transport commits the
    answers it held."""
    version = INSTANTS.record_ns - 1
    row = _row(version, org=ORG, namespace=NS, value=QUOTE)
    answer = _judge(_bounds(version), _head(version), rows=[row], label=LabelScope(targets=(NS,)))
    read = past_time.PastRead(
        {"k": answer},
        past_time._coverage(INSTANTS, NS, [answer], history=past_time.HistoryStart(), window=None),
    )

    async def read_keys(*_a: Any, **_k: Any) -> past_time.PastRead:
        return read

    # The clock the history was judged at, so the cited version is no future one.
    monkeypatch.setattr(past_time, "utc_now", lambda: NOW)
    receipts: list[dict[str, Any]] = []
    exposures: list[dict[str, Any]] = []
    monkeypatch.setattr(past_time, "read_keys", read_keys)
    monkeypatch.setattr(rr.RECEIPTS, "enqueue", receipts.extend)
    monkeypatch.setattr(exposure_ledger.EXPOSURES, "enqueue", exposures.extend)
    monkeypatch.setattr(
        instances, "live_rows", lambda: [{"schema_version": receipts_store.MIGRATION_V2}]
    )
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    text = f'[memory:k@v{version} | "{QUOTE}"]'

    def queued() -> list[tuple[Any, ...]]:
        return [(r["kind"], r["namespace"], r["item_key"], r["version"]) for r in receipts] + [
            (e["operation"], e["namespace"], e["user_id"], e["returned_keys"]) for e in exposures
        ]

    read_once = [(MEMORY, NS, "k", version), ("memory.get", NS, "ada", ["k"])]
    out = await checker.check_text(ORG, NS, text, user_id="ada", session_id="-")
    assert [(c.state, c.reason) for c in out.text_citations] == [("resolved", "")]
    assert queued() == read_once

    receipts.clear()
    exposures.clear()
    with bind_budget(ReplyBudget(chars=10_000, bound_by="call")), rr.deferring():
        await checker.check_text(ORG, NS, text, user_id="ada", session_id="-")
        # The receipt waits for the reply to be fitted; the exposure row does not.
        assert queued() == read_once[1:]
        await rr.flush_deferred(None)
    assert queued() == read_once


# How long the policy's trace read takes in the refusal case.
_TRACE_READ_S = 0.02

# A `forbid` rule on every memory op whose leaf always holds (a count is never below zero):
# it names no op the transport asks about for knowledge.citations.check.
_DENY_MEMORY_READS = {
    "policy_id": "no-memory-reads",
    "effect": "forbid",
    "actions": ["memory.*"],
    "condition": json.dumps(
        {
            "op": "count_within",
            "within": "1h",
            "operation": ["memory.set"],
            "cmp": "gte",
            "value": 0,
        }
    ),
    "description": "",
    "enabled": True,
    "mode": "inherit",
}


async def test_a_memory_read_a_history_policy_refuses_is_not_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule on memory.get judges each memory citation's read as it judges that call made
    directly, under the labels of the call the transport kept: a refused read answers
    `policy` and leaves no read, receipt or exposure row, and the draft's other citations
    still answer. The ask's trace read is a gate's wait, which the op's budget gains."""
    decisions: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    exposures: list[dict[str, Any]] = []

    async def list_rules(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        return [_DENY_MEMORY_READS]

    async def insert_decision(row: dict[str, Any], **_: Any) -> None:
        decisions.append(row)

    class _Trace:
        async def query_all(self, _sql: str, _params: Any = None) -> list[dict[str, int]]:
            await asyncio.sleep(_TRACE_READ_S)
            return [{"protected_history": 0, "n": 0}]

    async def flushed() -> None:
        return None

    async def read_keys(*_a: Any, **_k: Any) -> past_time.PastRead:
        raise AssertionError("a version the policy refuses is read")

    monkeypatch.setattr(settings, "policy_mode", "enforce")
    monkeypatch.setattr(policy_repo, "list_rules", list_rules)
    monkeypatch.setattr(policy_repo, "insert_decision", insert_decision)
    monkeypatch.setattr("server.core.ch.get_client", _Trace)
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(flush_now=flushed)
    )
    monkeypatch.setattr(past_time, "read_keys", read_keys)
    monkeypatch.setattr(rr.RECEIPTS, "enqueue", receipts.extend)
    monkeypatch.setattr(exposure_ledger.EXPOSURES, "enqueue", exposures.extend)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(settings, "memory_exposure_ledger_enabled", True)
    history_policy.invalidate()
    labels = {"agent": "bot", "user_id": "ada", "session_id": "-"}
    try:
        with request_work.bind(request_work.begin()):
            policy_gate.keep_call(
                OPERATIONS_BY_NAME["knowledge.citations.check"],
                labels,
                {},
                request_id="r",
                asked=(ORG, NS),
                exposed_as=("bot", "ada", "-"),
            )
            assert await _check("[memory:k@v7] [memory:k@v7] [help:a.md]", user_id="ada") == [
                ("k", "unresolved", "policy"),
                ("k", "unresolved", "policy"),
                ("a.md", "unresolved", "kind_not_checked"),
            ]
            assert request_work.gate_wait_ms() >= _TRACE_READ_S * 1000
            await policy_gate.drain()
    finally:
        history_policy.invalidate()
    assert receipts == [] and exposures == []
    # One ask for the one cited version, filed under the kept call's labels.
    [row] = decisions
    assert (row["operation"], row["namespace"], row["agent"], row["user_id"]) == (
        "memory.get",
        NS,
        "bot",
        "ada",
    )
    assert row["enforced"] and row["determining_rules"] == ["no-memory-reads"]


async def test_no_source_text_reaches_the_answer(
    docs: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs.put("doc", "Retention: the sweep keeps every pinned row and a secret canary.")
    docs.install(monkeypatch)
    secret = MemoryGetOutput(found=True, verdict="value", since="current", value="canary value")
    monkeypatch.setattr(checker, "_memory_get", _memory([], {"k": secret}))
    out = await app.handle_knowledge_citations_check(
        _input(text=f'[doc:doc | "{QUOTE}"] [doc:doc] [memory:k@v1]')
    )
    assert [c.state for c in out.text_citations] == ["resolved"] * 3
    assert "canary" not in out.model_dump_json()
