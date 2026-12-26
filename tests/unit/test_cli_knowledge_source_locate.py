"""`loom knowledge source locate`: the request it sends, the lines its text form prints for
each entry, each kept on its line, and its exit code."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.cli import knowledge_source_locate as locate_cli
from server.knowledge.api.models_source_locate import (
    KnowledgeSourceLocateEntry,
    KnowledgeSourceLocateHolder,
    KnowledgeSourceLocateMatch,
    KnowledgeSourceLocateOutput,
    KnowledgeSourceLocateUnrecognised,
)
from tests.unit.knowledge_source_cli import answer_every_call, run_source

SCOPE = ["--namespace", "docs", "--org", "acme"]
LINK = "https://docs.example.com/d/1"


def _answer() -> dict[str, Any]:
    kept = KnowledgeSourceLocateMatch(
        source="handbook",
        kind="notion",
        state="excluded",
        address="notion:page:1",
        reason="person",
        holders=[
            KnowledgeSourceLocateHolder(
                entry_id="sx_1", created_at="2026-03-04T05:06:07+00:00", whole=True
            ),
            KnowledgeSourceLocateHolder(entry_id="sx_2", created_at="", whole=False),
        ],
    )
    shut = KnowledgeSourceLocateMatch(source="drive", kind="gdrive", listing_state="fresh")
    nothing = KnowledgeSourceLocateUnrecognised(
        message="link not recognised",
        kinds_not_reading=["slack"],
        sources_without_pattern=["pages", "tables\nsecond"],
    )
    return KnowledgeSourceLocateOutput(
        entries=[
            KnowledgeSourceLocateEntry(entry=LINK, matches=[kept, shut], more=True),
            KnowledgeSourceLocateEntry(entry="x\x1b[2J", unrecognised=nothing),
        ]
    ).model_dump()


def test_the_text_form_prints_each_entry_and_its_documents(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = answer_every_call(monkeypatch, 200, _answer())
    assert run_source(["locate", *SCOPE, LINK, "x"]) == 0
    assert sent == [
        {
            "op": "knowledge.source.locate",
            "org": "acme",
            "namespace": "docs",
            "entries": [LINK, "x"],
        }
    ]
    assert capsys.readouterr().out.splitlines() == [
        LINK,
        "  excluded\thandbook\tnotion:page:1\tperson\t-\tsx_1 2026-03-04, sx_2 - (turns)",
        "  not admitted\tdrive\t-\tlisting fresh\t-\t-",
        "  more documents match; give a document's address to see it alone",
        "x [2J",
        "  link not recognised",
        "  kinds whose link forms do not read it: slack",
        "  sources with no link pattern: pages, tables second",
    ]


def test_source_narrows_the_call_and_json_prints_the_answer_whole(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = _answer()
    sent = answer_every_call(monkeypatch, 200, answer)
    assert run_source(["locate", *SCOPE, LINK, "--source", "handbook", "--json"]) == 0
    assert sent[0]["source"] == "handbook"
    assert json.loads(capsys.readouterr().out) == answer


def test_a_refusal_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer_every_call(
        monkeypatch, 403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "admin"}}
    )
    assert run_source(["locate", *SCOPE, LINK]) == 1
    assert "knowledge.source.locate" in capsys.readouterr().err


def test_a_match_line_marks_an_empty_cell() -> None:
    line = locate_cli.match_line({"state": "indexed", "source": "wiki", "address": "a"})
    assert line == "indexed\twiki\ta\t-\t-\t-"


def test_every_match_line_keeps_the_columns_in_place() -> None:
    """A document in an item the caller is not admitted to prints as many cells as any
    other, its address empty: no cell lands in another's column."""
    for match in _answer()["entries"][0]["matches"]:
        assert len(locate_cli.match_line(match).split("\t")) == 6
