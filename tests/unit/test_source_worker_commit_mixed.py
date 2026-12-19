"""A worker and a server one build apart on the reader's report. A worker sends the
reader's options and counts on a turn's last commit without asking the server first: a
server one build behind has no field for either, so both transports serve the commit and
name the two keys in `ignored_args`, and the turn lands. A worker one build behind sends
neither, and the server stores its commit as before."""

from __future__ import annotations

import dataclasses
from typing import Any

from pydantic import create_model

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check

_REPORT = ("reader_options", "reader_stats")
_COMMIT = OPERATIONS_BY_NAME["knowledge.source.worker.commit"]


def _behind() -> Any:
    """The commit op as a server one build behind declares it: without the report."""
    fields: Any = {
        name: (field.annotation, field)
        for name, field in KnowledgeSourceWorkerCommitInput.model_fields.items()
        if name not in _REPORT
    }
    model = create_model(
        "KnowledgeSourceWorkerCommitInput",
        __config__=KnowledgeSourceWorkerCommitInput.model_config,
        **fields,
    )
    return dataclasses.replace(_COMMIT, input_model=model)


def _last_commit(**report: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "name": "docs",
        "claim": "w1.1.claim",
        "seq": 3,
        "checkpoint": "",
        "counts": {"listed": 4, "uploaded": 2},
        "done": True,
        "listing": "complete",
        "error": "",
        "observations": [],
        **report,
    }


def test_a_server_one_build_behind_serves_the_report_and_names_it_ignored() -> None:
    """Fails when a server without the two fields refuses the commit before its handler
    (a close match for a field it has, which a write refuses) or answers it without
    naming both keys in `ignored_args`, so a worker could not tell what was dropped."""
    behind = _behind()
    assert not set(_REPORT) & set(behind.input_model.model_fields)
    args = _last_commit(
        reader_options={
            "follow_redirects": "same_origin",
            "markdown_alternate": {"mode": "suffix"},
        },
        reader_stats={"redirects_followed": 1},
    )
    assert arg_check.named_argument_error(behind, args) is None
    stored = behind.input_model.model_validate(args)
    assert not set(_REPORT) & stored.model_dump().keys()
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1", next_due_s=900)
    body = arg_check.response_body(behind, args, answer)
    assert body["status"] == "ok"
    assert body["ignored_args"] == list(_REPORT) and "did_you_mean" not in body
    # This build reads both, and names neither.
    assert "ignored_args" not in arg_check.response_body(_COMMIT, args, answer)


def test_a_worker_one_build_behind_commits_as_before() -> None:
    """Fails when a commit without the report is refused, or reads as one that reports
    options or counts, which would replace what an earlier turn stored."""
    args = _last_commit()
    assert arg_check.named_argument_error(_COMMIT, args) is None
    commit = KnowledgeSourceWorkerCommitInput.model_validate(args)
    assert (commit.reader_options, commit.reader_stats) == (None, None)
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1")
    assert "ignored_args" not in arg_check.response_body(_COMMIT, args, answer)
