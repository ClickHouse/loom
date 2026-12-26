"""A server one build behind on a source's contract fields: `modes`, `lag_bounds` and
`terms` of `knowledge.source.update`, `knowledge.source.worker_assign` and its preview,
and `contract` of a done `knowledge.source.worker.commit`. Such a server serves an update
and a commit, names each field in `ignored_args` and writes nothing of it. An assignment
or a preview that carries `terms` it refuses before its handler as UNKNOWN_ARGUMENT,
since `terms` is a close match of its field `items`, so nothing of the call is written;
one that carries `modes` or `lag_bounds` alone it serves and names them. A server of this
build reads them all and names none."""

from __future__ import annotations

import dataclasses
from typing import Any

from pydantic import create_model

from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerCommitOutput
from server.knowledge.api.models_sources import (
    KnowledgeSourceUpdateOutput,
    KnowledgeSourceWorkerAssignOutput,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check

CONTRACT_FIELDS = ("lag_bounds", "modes", "terms")
ASSIGN_OPS = ("knowledge.source.worker_assign", "knowledge.source.worker_assign_preview")
MODES = {"documents": {"name": "none"}}
LAG_BOUNDS = {"content_s": 600}
TERMS = {"storage": "bounded", "bounded_days": 30}


def _behind(op_name: str, new: tuple[str, ...]) -> Any:
    """`op_name` as a server one build behind declares it: without the `new` fields."""
    op = OPERATIONS_BY_NAME[op_name]
    fields: Any = {
        name: (field.annotation, field)
        for name, field in op.input_model.model_fields.items()
        if name not in new
    }
    model = create_model(op.input_model.__name__, __config__=op.input_model.model_config, **fields)
    return dataclasses.replace(op, input_model=model)


def _assignment(**contract: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "fleet-scout",
        "name": "notes",
        "worker_subject": "sa:fleet:scout",
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": "ab" * 32,
        "selection": "selected",
        "items": [{"id": "page-1"}],
        **contract,
    }


# Fails when a server without the fields refuses an update that sends them, or serves it
# without naming each one, so the SDKs could not raise their not-applied error.
def test_an_update_is_served_and_names_each_field_ignored() -> None:
    behind = _behind("knowledge.source.update", CONTRACT_FIELDS)
    args = {
        "org": "acme",
        "namespace": "support",
        "name": "team-wiki",
        "modes": MODES,
        "lag_bounds": LAG_BOUNDS,
        "terms": TERMS,
    }
    assert arg_check.named_argument_error(behind, args) is None
    answer = KnowledgeSourceUpdateOutput(name="team-wiki")
    body = arg_check.response_body(behind, args, answer)
    assert sorted(body["ignored_args"]) == list(CONTRACT_FIELDS) and "did_you_mean" not in body
    current = OPERATIONS_BY_NAME["knowledge.source.update"]
    assert "ignored_args" not in arg_check.response_body(current, args, answer)


# Fails when a server without the fields serves an assignment carrying `terms`, which it
# would write without them, or answers the refusal without naming the close match.
def test_an_assignment_carrying_terms_is_refused_and_writes_nothing() -> None:
    for op_name in ASSIGN_OPS:
        behind = _behind(op_name, CONTRACT_FIELDS)
        refused = arg_check.named_argument_error(behind, _assignment(modes=MODES, terms=TERMS))
        assert refused is not None, op_name
        detail = refused.error_detail()
        assert detail["code"] == "UNKNOWN_ARGUMENT"
        assert detail["did_you_mean"] == {"terms": "items"}
        assert "Nothing was written" in detail["message"]


def test_an_assignment_with_modes_or_lag_bounds_alone_is_served_and_names_them() -> None:
    args = _assignment(modes=MODES, lag_bounds=LAG_BOUNDS)
    answer = KnowledgeSourceWorkerAssignOutput(name="notes", source_id="s-1", created=True)
    for op_name in ASSIGN_OPS:
        behind = _behind(op_name, CONTRACT_FIELDS)
        assert arg_check.named_argument_error(behind, args) is None, op_name
    behind = _behind("knowledge.source.worker_assign", CONTRACT_FIELDS)
    body = arg_check.response_body(behind, args, answer)
    assert sorted(body["ignored_args"]) == ["lag_bounds", "modes"]
    assert "did_you_mean" not in body
    for op_name in ASSIGN_OPS:
        current = OPERATIONS_BY_NAME[op_name]
        assert arg_check.named_argument_error(current, _assignment(terms=TERMS)) is None


# Fails when a server without `contract` refuses a done commit that declares one, which
# would fail the worker's turn, or serves it without naming the field.
def test_a_done_commit_declaring_a_contract_is_served_and_names_it_ignored() -> None:
    # A build without `contract` has no `revision_contract` or `table_contract` either:
    # both came after it.
    behind = _behind(
        "knowledge.source.worker.commit", ("contract", "revision_contract", "table_contract")
    )
    args = {
        "org": "acme",
        "namespace": "fleet-scout",
        "name": "notes",
        "claim": "w1.1.claim",
        "seq": 3,
        "checkpoint": "",
        "done": True,
        "listing": "complete",
        "contract": {"data_sets": [{"name": "pages", "words": ["listing"]}]},
    }
    assert arg_check.named_argument_error(behind, args) is None
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1")
    body = arg_check.response_body(behind, args, answer)
    assert body["status"] == "ok"
    assert body["ignored_args"] == ["contract"] and "did_you_mean" not in body
