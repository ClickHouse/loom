"""The `insights.query` answer keeps the fields an assistant citation of a statement binds
to (`server.assistant.app.evidence`), with their types: a rename or a retype fails here
before it unbinds every such citation."""

from __future__ import annotations

from typing import Any

from server.insights.api.models_analysis import AnalysisColumn, InsightsQueryOutput

# Each field a citation of a statement, and a step that shows it, reads.
BOUND: dict[str, Any] = {
    "statement": str,
    "sql_digest": str,
    "columns": list[AnalysisColumn],
    "rows": list[list[Any]],
    "truncated": bool,
}


def test_the_fields_a_citation_reads_keep_their_names_and_types() -> None:
    fields = InsightsQueryOutput.model_fields
    assert {name: fields[name].annotation for name in BOUND} == BOUND


def test_an_answer_without_document_sets_returns_no_statement() -> None:
    # The citation check reads the SQL the call sent in its place.
    answer = InsightsQueryOutput(sql_digest="sha256:aa/8")
    assert (answer.statement, answer.columns, answer.rows, answer.truncated) == ("", [], [], False)
