"""What a user erasure writes over the `args` map of a request ledger row: `<erased>` over
every entry that names or digests what the call addressed, on the request side and the
result side, and nothing over an entry under the name of a count, a flag, a mode or
`source_id`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from server.core.errors import ValidationError
from server.core.request_work import RequestWork
from server.erasure.domain.scopes import ERASED
from server.erasure.store import steps_memory as memory_steps
from server.memory.api.models_crud import MemorySetOutput
from server.observability.event_args import (
    COUNTED_KEYS,
    IDENTIFIER_KEYS,
    IDENTITY_KEYS,
    RESULT_PREFIX,
    TEXT_KEYS,
    UNPLACED_ROW_KEYS,
    project_args,
    project_result,
    request_work_columns,
)
from server.observability.ledger import _error_args
from server.operations.content import _scan, _Shape
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_KEY, _PREFIX, _VALUE, _QUERY, _ADDRESS = (
    "notes/one",
    "notes/",
    "plain text",
    "find notes",
    "doc://made-up/one",
)
_MEMORY_ID = "0b0e5a36-58f0-4b55-9a1c-3f3a1b2c4d5e"
_DECIDED, _KIND, _ROLE, _MEMBER = (
    "keep the made-up notes",
    "made-up-kind",
    "made-up-role",
    "made-up-member",
)
_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_SOURCE = "made-up-source"
# What the calls send and are answered, the tags as one entry of a row holds them.
_SENT = (
    _KEY,
    _PREFIX,
    _VALUE,
    _QUERY,
    _ADDRESS,
    "a,b",
    _MEMORY_ID,
    _DECIDED,
    _KIND,
    _ROLE,
    _MEMBER,
    _COMMIT,
)

_CALLS: dict[str, dict[str, Any]] = {
    "memory.set": {"memory_key": _KEY, "value": _VALUE, "tags": ["a", "b"]},
    "memory.get": {"memory_key": _KEY},
    "memory.search": {"query": _QUERY, "top_k": 5},
    "memory.list": {"prefix": _PREFIX},
    "knowledge.get": {"source_uri": _ADDRESS, "source_id": _SOURCE},
    # Names of a count, a flag or a mode that these ops fill with a text, a key or names.
    "decision.record": {"scenario": _QUERY, "reasoning": _VALUE, "outcome": _DECIDED},
    "task.create": {"inbox": "made-up-inbox", "kind": _KIND, "title": _VALUE},
    "run.begin": {"goal": _VALUE, "role": _ROLE},
    "code.changed_paths": {"base_commit": "0" * 40, "as_of": _COMMIT},
    "memory.ask": {"question": _QUERY},
    "live.source.set_spec": {"name": _MEMBER, "spec": {}},
    "memory.bulk_set": {"items": [{"memory_key": _KEY, "value": _VALUE}]},
    # A call refused with a message that prints an address unquoted.
    "knowledge.bulk_add": {"entries": [{"source_uri": _ADDRESS, "content": _VALUE}] * 2},
}
# What a call is answered, where a row of the case holds entries of its answer.
_ANSWERS: dict[str, Any] = {
    "memory.set": MemorySetOutput(
        version=3,
        memory_id=_MEMORY_ID,
        content_sha256=hashlib.sha256(_VALUE.encode()).hexdigest(),
        status="active",
        namespace="team",
        memory_key=_KEY,
    ),
    "memory.ask": {"premise_conflict": _KEY},
    "live.source.set_spec": {"removed": [_MEMBER]},
    "memory.bulk_set": {"proposed": [_KEY]},
}
_REFUSED = "knowledge.bulk_add"
# The row that sits in the private stream.
_PRIVATE = "knowledge.get"


def _args(op: str, user_id: str) -> dict[str, str]:
    """The `args` map of one call of `op`, as the ledger builds it: the projections of its
    arguments and of its answer, the request's work and a failed call's error."""
    identity = {"org": "org-a", "namespace": "team", "agent": "api", "user_id": user_id}
    args = project_args({**identity, **_CALLS[op]}, OPERATIONS_BY_NAME[op].input_model)
    if op in _ANSWERS:
        args |= project_result(_ANSWERS[op], op_name=op)
    if op == _PRIVATE:
        work = RequestWork(ch_statements=4, marked_sections=[f"team|{_ADDRESS}#intro"])
        args |= request_work_columns(work)
    if op == _REFUSED:
        refusal = ValidationError(f"entries name a source_uri more than once: {_ADDRESS}")
        args |= _error_args(refusal, keep_error_message=True)
    return args


def _row(op: str, *, org: str = "org-a", user_id: str = "u1") -> dict[str, Any]:
    return event_row(
        org=org,
        namespace="team",
        agent="api",
        user_id=user_id,
        operation=op,
        request_id=f"{org}/{user_id}/{op}",
        memory_key=_CALLS[op].get("memory_key", ""),
        success=op != _REFUSED,
        args=_args(op, user_id),
    )


async def _rows(kept: KeptCH) -> dict[str, dict[str, Any]]:
    rows = await kept.query_all(
        "SELECT * FROM (SELECT * FROM loom.agent_events UNION ALL "
        "SELECT * FROM loom.agent_events_private) ORDER BY request_id"
    )
    return {r["request_id"]: r for r in rows}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_rewrites_what_each_row_addressed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row a user erasure selects keeps, in any column, a key, a prefix, an
    address, a tag, an id, a decided outcome, a chosen kind or role, a member name or a
    commit its call sent or was answered, or a SHA-256 of one; when the message of its
    failed call stays; when a count, a flag, a status, an error class or the entry under
    `source_id` of that row is rewritten or an empty entry is filled; or when a row of
    another user or another org changes."""
    rows = [_row(op) for op in _CALLS]
    others = [_row("memory.set", user_id="u2"), _row("memory.set", org="org-b")]
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    public = [r for r in rows if r["operation"] != _PRIVATE]
    kept.create(insert_sql("loom.agent_events", [*public, *others]))
    # One row sits in the private stream, which the step rewrites too.
    private = [r for r in rows if r["operation"] == _PRIVATE]
    kept.create(insert_sql("loom.agent_events_private", private))
    before = await _rows(kept)
    assert len(before) == len(rows) + len(others)
    # The projections wrote what the expectations below rewrite.
    sent = before["org-a/u1/memory.set"]["args"]
    assert sent["memory_key"] == sent["out_memory_key"] == _KEY and sent["tags"] == "a,b"
    assert sent["out_duplicate_of"] == "" and sent["out_status"] == "active"
    assert before["org-a/u1/decision.record"]["args"]["outcome"] == _DECIDED
    assert before["org-a/u1/memory.ask"]["args"]["out_premise_conflict"] == _KEY
    assert _ADDRESS in before[f"org-a/u1/{_REFUSED}"]["args"]["error"]

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    # The spend rollup's step needs its refreshable view.
    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    assert await memory_steps.scrub_events_by_user("org-a", "u1", ["u1"], ch=kept) == len(rows)  # type: ignore[arg-type]
    after = await _rows(kept)

    erased = {
        "memory.set": {
            "_sha256": ERASED,
            "memory_key": ERASED,
            "tags": ERASED,
            "value": ERASED,
            "out_conflict_verdict": "",
            "out_content_sha256": ERASED,
            "out_dry_run": "false",
            "out_duplicate_of": "",
            "out_memory_id": ERASED,
            "out_memory_key": ERASED,
            "out_noop": "false",
            "out_pinned": "false",
            "out_status": "active",
            "out_version": ERASED,
        },
        "memory.get": {"_sha256": ERASED, "memory_key": ERASED},
        "memory.search": {"_sha256": ERASED, "query": ERASED, "top_k": "5"},
        "memory.list": {"_sha256": ERASED, "prefix": ERASED},
        # The entry under `source_id` and the counts of the request's work stay as written
        # beside the rewritten addresses.
        "knowledge.get": {
            "_sha256": ERASED,
            "source_uri": ERASED,
            "source_id": _SOURCE,
            "out_ch_statements": "4",
            "out_ch_read_rows": "0",
            "out_ch_read_bytes": "0",
            "out_ch_elapsed_ms": "0.0",
            "out_marked_sections": ERASED,
        },
        "decision.record": {"_sha256": ERASED, "reasoning": ERASED, "outcome": ERASED},
        "task.create": {"_sha256": ERASED, "kind": ERASED, "title": ERASED},
        "run.begin": {"_sha256": ERASED, "goal": ERASED, "role": ERASED},
        "code.changed_paths": {"_sha256": ERASED, "as_of": ERASED},
        "memory.ask": {"_sha256": ERASED, "question": ERASED, "out_premise_conflict": ERASED},
        "live.source.set_spec": {"_sha256": ERASED, "name": ERASED, "out_removed": ERASED},
        "memory.bulk_set": {"_sha256": ERASED, "items": "1", "out_proposed": ERASED},
        _REFUSED: {"_sha256": ERASED, "error_class": "ValidationError", "error": ERASED},
    }
    assert erased.keys() == _CALLS.keys()
    for op, expected in erased.items():
        row, written = after[f"org-a/u1/{op}"], before[f"org-a/u1/{op}"]
        # The map keeps its keys: only values are rewritten.
        assert row["args"].keys() == written["args"].keys(), op
        assert row["args"] == expected, op
        assert row["user_id"] == ERASED, op
        assert row["memory_key"] == (ERASED if "memory_key" in _CALLS[op] else ""), op
        # Every other column, the cost columns among them, is as written.
        rewritten = ("args", "user_id", "memory_key")
        assert {k: v for k, v in row.items() if k not in rewritten} == {
            k: v for k, v in written.items() if k not in rewritten
        }, op
        stored = json.dumps(row, default=str)
        for value in _SENT:
            digest = hashlib.sha256(value.encode()).hexdigest()
            for found in (value, digest, digest[:16]):
                assert found not in stored, (op, found)
    for request_id in ("org-a/u2/memory.set", "org-b/u1/memory.set"):
        assert after[request_id] == before[request_id], request_id


def test_the_scrub_list_follows_the_classification() -> None:
    """Fails when the list an erasure rewrites lacks a key that names or digests what a
    call addressed, under its own name or the result prefix, or holds an identity column,
    `source_id`, or the name of a count, a flag or a mode that no op fills with a text, a
    key or names; or when a scrub statement lacks a listed name or rewrites an empty
    entry."""
    listed = set(memory_steps.ARGS_SCRUB_KEYS)
    assert len(listed) == len(memory_steps.ARGS_SCRUB_KEYS)
    for name in (
        "_sha256",
        "value",
        "query",
        "source_uri",
        "prefix",
        "tags",
        "out_memory_key",
        "out_memory_id",
        "out_content_sha256",
        "out_marked_sections",
        "out_document_sections",
        "out_doc_sets",
        "recall_cause",
        "error",
        "outcome",
        "out_premise_conflict",
        "kind",
        "role",
        "out_removed",
        "out_proposed",
        "as_of",
    ):
        assert name in listed, name
    for name in (
        "source_id",
        "out_source_id",
        "top_k",
        "scope",
        "error_class",
        "out_status",
        "out_noop",
        "out_ch_statements",
    ):
        assert name not in listed, name
    named = memory_steps._ARGS_NAMED
    assert named <= UNPLACED_ROW_KEYS
    for name in (UNPLACED_ROW_KEYS - named) | COUNTED_KEYS | IDENTITY_KEYS:
        assert not {name, RESULT_PREFIX + name} & listed, name
    for name in ((IDENTIFIER_KEYS - UNPLACED_ROW_KEYS) | TEXT_KEYS | named) - {"source_id"}:
        assert {name, RESULT_PREFIX + name} <= listed, name
    for statement in (memory_steps._USER_EVENTS_SCRUB, memory_steps._SPEAKER_EVENTS_SCRUB):
        assert "AND v != ''" in statement
        for name in listed:
            assert f"'{name}'" in statement, name


_WORD = "a word of Loom's code, a stored state or the echo of the request's mode or label"
_MAP = "a map: a row holds one as numbers under names of Loom's code, or not at all"
_LABEL = "a mode or a label of the client or the deployment by intent, as the call sent it"
_AS_WRITTEN = "stays as written: the cost reports and a source's spend group by it"
# The entries under a kept name that an op declares with a type that can hold text and
# that the scrub leaves as written, each with what it holds.
_REVIEWED: dict[str, str] = {
    **dict.fromkeys(
        (
            "build",
            "consumer",
            "format",
            "mid_model",
            "mid_routes",
            "rerank",
            "route",
            "scope",
            "traffic_class",
        ),
        _LABEL,
    ),
    **dict.fromkeys(
        (
            "out_abstain_code",
            "out_action",
            "out_attribution_note",
            "out_conflict_verdict",
            "out_decision",
            "out_deep_reason",
            "out_format",
            "out_grounding",
            "out_mode",
            "out_observation_date_source",
            "out_on_expire",
            "out_premise_verdict",
            "out_reinforcement",
            "out_route",
            "out_route_reason",
            "out_scope",
            "out_segmenter",
            "out_skipped_reason",
            "out_status",
        ),
        _WORD,
    ),
    **dict.fromkeys(
        (
            "out_coverage",
            "out_prompt_blocks",
            "out_reason_counts",
            "out_rerank",
            "out_sections",
            "out_verdict_counts",
        ),
        _MAP,
    ),
    "source_id": _AS_WRITTEN,
    "out_source_id": _AS_WRITTEN,
}


def _holds_text(annotation: Any) -> bool:
    """Whether a field of this type can hold text, by the walk that classifies the content
    of every op's answer: a number, a flag, a time, an enum, a `Literal`, a model, and an
    optional or a list of those hold none; an alias is read as the type it names."""
    shape = _Shape()
    _scan(annotation, "", shape)
    return shape.text


def _text_under_a_kept_name(models: Iterable[tuple[str, type[BaseModel]]]) -> set[str]:
    """The row entries of the top-level fields of `models`, each (the prefix of its side,
    model), that stand under a name the scrub keeps by classification and whose type can
    hold text."""
    kept = UNPLACED_ROW_KEYS | {"source_id"}
    return {
        prefix + name
        for prefix, model in models
        for name, field in model.model_fields.items()
        if name in kept and _holds_text(field.annotation)
    }


def test_every_kept_name_an_op_declares_as_text_is_rewritten_or_reviewed() -> None:
    """Fails when the input or the output model of an op declares, under the name of a
    count, a flag or a mode or under `source_id`, a top-level field whose type can hold
    text, unless the scrub rewrites its entry or `_REVIEWED` says what the entry holds; or
    when `_REVIEWED` holds an entry the scrub rewrites or no op declares so. Whoever adds
    such a field gives it a closed type, adds its name to `steps_memory._ARGS_NAMED`, or
    reviews it here."""

    class MadeUp(BaseModel):
        top_k: str
        depth: list[str] | None = None
        limit: int | None = None
        mode: Literal["a", "b"] = "a"
        memory_key: str = ""

    sides = [("", MadeUp), (RESULT_PREFIX, MadeUp)]
    assert _text_under_a_kept_name(sides) == {"top_k", "out_top_k", "depth", "out_depth"}
    declared = _text_under_a_kept_name(
        (prefix, model)
        for op in ALL_OPERATIONS
        for prefix, model in (("", op.input_model), (RESULT_PREFIX, op.output_model))
    )
    listed = set(memory_steps.ARGS_SCRUB_KEYS)
    assert sorted(declared - listed - _REVIEWED.keys()) == []
    assert sorted(_REVIEWED.keys() & listed) == []
    assert sorted(_REVIEWED.keys() - declared) == []
