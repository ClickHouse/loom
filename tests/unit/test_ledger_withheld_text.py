"""The ledger row of a call, and the audit row of a write, keep nothing of a text a
secret's screen or the `high` tier withholds from a reader the row has, so the row
confirms no guess of that text.

`loom.agent_events.args` keeps a text argument as `sha256:<16 hex>/<length>` and the whole
call as `_sha256`, both unkeyed, and `erasure.export` hands the rows to a namespace admin.
A document's screen stores a PIN as a placeholder, and a `high` memory value is kept from
a reader below its tier, yet a digest of the text as sent would let that reader test every
guess offline, and a viewer's `policy.check` online: ten thousand PINs is a loop. So the
input marks each such field `LedgerWithheld` (`server/operations/base.py`): where its mark
withholds the text sent there, the map and its digest are built without the field and the
row keeps only its length under `_withheld` (`event_args.read_args`,
`event_args.project_args`), and the answer's prompt keys go too
(`ledger._TEXT_HASH_RESULT`). An argument named for a SHA-256 is left out of every call,
and an answer's `content_sha256` is kept for `skill.get` alone. The policy gate, a
`policy.check` dry run and the stored row read the call alike. An audit row built from an
input keeps only the length of a marked field (`audit.input_subject`), and a write's
receipt keeps no hash of a `high` row (`sensitivity.receipt_hash`)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from enum import Enum
from types import SimpleNamespace, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import pytest
from pydantic import BaseModel, TypeAdapter

from server.core import ch as ch_core
from server.core.hashing import sha256_value
from server.identity.api.models_policy import PolicyCheckInput
from server.identity.app import history_policy_ops, namespace_classification, policy_gate
from server.knowledge.domain import screen
from server.memory.api import models_common
from server.memory.app.decision import handle_decision_record
from server.memory.app.write import handle_memory_set
from server.memory.domain.sensitivity import holds_high_text, receipt_hash, resolve_sensitivity
from server.observability import events, ledger
from server.observability.audit import input_subject, names_a_hash
from server.observability.event_args import IDENTITY_KEYS, WITHHELD_KEY, project_args
from server.observability.events import AgentEvent, EventEmitter
from server.observability.instance import stamps
from server.observability.token_estimate import estimate_value
from server.operations.base import LEDGER_WITHHELD, WITHHELD_READ_CHARS, LedgerWithheld
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._call_graph import paths_to
from tests.unit.ch_fake import RecordingCH

_IDENTITY = {"org": "acme", "namespace": "team", "agent": "a", "user_id": "-", "session_id": "-"}
_SCOPE = {"org": "acme", "namespace": "team"}
_PINS = [f"{n:04d}" for n in range(10_000)]
_SECRET = "Door PIN: {pin}"
_PLAIN = ("the lobby opens at nine", "the lobby opens at ten!")


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


Stored = Callable[..., dict[str, str]]


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Stored:
    """The `args` of the ledger row a call of an op is recorded with, given its body and
    the answer it returned."""
    emitter = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)

    def row_args(op_name: str, body: dict[str, Any], result: Any = None) -> dict[str, str]:
        ledger.emit_agent_event(
            op_name=op_name,
            identity=_IDENTITY,
            request_id="r",
            latency_ms=1,
            success=True,
            error_code="",
            raw_args=body,
            result=result,
        )
        return emitter.events[-1].args

    return row_args


def _outsider_digest(value: Any) -> str:
    """The digest a reader with no secret computes of a guessed argument object, as the
    ledger digests one: key-sorted compact JSON, SHA-256, 16 hex."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _outsider_text_digest(text: str) -> str:
    """The ledger's form of a text argument, as a reader with no secret computes it."""
    return f"sha256:{hashlib.sha256(text.encode()).hexdigest()[:16]}/{len(text)}"


def _without_identity(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key not in IDENTITY_KEYS}


def _confirmed(row: dict[str, str], body_of: Callable[[str], dict[str, Any]]) -> list[str]:
    """The guessed PINs a value of `row` confirms: the digest of the guessed text, of the
    guessed call, or the hash of the guessed text an answer or a precondition holds, which
    the server computes as `sha256_value` (compact JSON: a string is hashed with its
    quotes)."""
    values = set(row.values())
    return [
        pin
        for pin in _PINS
        if {
            _outsider_text_digest(_SECRET.format(pin=pin)),
            _outsider_digest(_without_identity(body_of(pin))),
            sha256_value(_SECRET.format(pin=pin)),
        }
        & values
    ]


def _withheld_lengths(row: dict[str, str]) -> dict[str, int]:
    """The `_withheld` entry of `row` as {field: chars}."""
    pairs = (item.split("=") for item in row.get(WITHHELD_KEY, "").split(",") if item)
    return {field: int(chars) for field, chars in pairs}


def test_a_document_whose_pin_the_screen_removes_leaves_no_guess_to_confirm(
    stored: Stored,
) -> None:
    """Fails when the row of a `knowledge.add` call holds a digest against which a reader
    of the export confirms the PIN the document's screen removed, or when the row differs
    with the PIN."""

    def body(pin: str) -> dict[str, Any]:
        return {
            **_SCOPE,
            "source_uri": "notes/door.md",
            "title": "Door",
            "content": _SECRET.format(pin=pin),
        }

    document = screen.document_key("acme", "team", "notes/door.md")
    kept = screen.scan(
        body("4471")["content"], policy="redact", hold_key=b"k" * 32, document=document
    )
    assert "4471" not in kept.text and kept.masked
    row = stored("knowledge.add", body("4471"))
    assert _confirmed(row, body) == []
    assert not any("4471" in value for value in row.values())
    assert row == stored("knowledge.add", body("9052"))


def test_a_memory_value_leaves_no_guess_to_confirm(stored: Stored) -> None:
    """Fails when the row of a `memory.set` holds a digest of the value or of the call, or
    the answer's hash of the value, or differs with the value, whatever tier the value
    reads as."""

    def body(pin: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", "memory_key": "door", "value": _SECRET.format(pin=pin)}

    def answer(pin: str) -> dict[str, Any]:
        return {"memory_id": "m1", "content_sha256": sha256_value(_SECRET.format(pin=pin))}

    assert resolve_sensitivity(None, _SECRET.format(pin="4471")) == "high"
    row = stored("memory.set", body("4471"), answer("4471"))
    assert _confirmed(row, body) == []
    assert row[WITHHELD_KEY] == f"value={len(_SECRET.format(pin='4471'))}"
    assert "value" not in row and "out_content_sha256" not in row
    assert row == stored("memory.set", body("9052"), answer("9052"))
    plain = {**_SCOPE, "agent": "a", "memory_key": "door", "value": _PLAIN[0]}
    assert resolve_sensitivity(None, _PLAIN[0]) != "high"
    kept = stored("memory.set", plain, {"content_sha256": sha256_value(_PLAIN[0])})
    assert kept[WITHHELD_KEY] == f"value={len(_PLAIN[0])}" and "value" not in kept
    assert "out_content_sha256" not in kept


@pytest.mark.parametrize("op_name", ["memory.set", "memory.pin"])
def test_a_restatement_of_a_held_high_row_leaves_no_guess_to_confirm(
    stored: Stored, op_name: str
) -> None:
    """Fails when the row of an agent's unlabelled call that restates a row a person
    wrote `high` and pinned holds a digest of the value or of the call, or differs with
    the value. The write keeps the held row's `high` level (`write.py`), which the call
    does not show: no label, and the detector reads the value below `high`."""

    def said(day: int) -> str:
        return f"The launch ships on March {day}"

    def restated(day: int) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", "memory_key": "launch", "value": said(day)}

    person = {**restated(13), "agent": "alice", "sensitivity": "high", "pinned": True}
    assert resolve_sensitivity(None, said(13)) != "high"
    guesses = {_outsider_text_digest(said(day)) for day in range(1, 32)} | {
        _outsider_digest(_without_identity(restated(day))) for day in range(1, 32)
    }
    for row in (stored(op_name, person), stored(op_name, restated(13))):
        assert not guesses & set(row.values())
        assert row[WITHHELD_KEY] == f"value={len(said(13))}" and "value" not in row
    assert stored(op_name, restated(13)) == stored(op_name, restated(17))


def test_a_revision_keeps_only_the_length_of_any_value(stored: Stored) -> None:
    """Fails when the row of a `memory.update_by_id` holds a digest of its value: the
    revision keeps the stored row's tier, which the call cannot tell."""
    row = stored("memory.update_by_id", {"org": "acme", "memory_id": "m1", "value": _PLAIN[0]})
    assert row[WITHHELD_KEY] == f"value={len(_PLAIN[0])}"
    assert _outsider_text_digest(_PLAIN[0]) not in row.values()


@pytest.mark.parametrize(
    ("op_name", "body"),
    [
        ("profile.set", {"label": "door", "value": "{secret}"}),
        ("profile.append", {"label": "door", "addition": "{secret}"}),
        ("profile.replace", {"label": "door", "old": "{secret}", "new": "{secret}"}),
        (
            "procedure.add",
            {"name": "open the door", "situation": "{secret}", "steps": ["{secret}", "push"]},
        ),
    ],
)
def test_a_profile_or_procedure_write_leaves_no_guess_to_confirm(
    stored: Stored, op_name: str, body: dict[str, Any]
) -> None:
    """Fails when the row of a call that writes a profile section or a procedure, each
    stored as a memory value, holds a digest of a PIN in its text or of the call, or
    differs with the PIN."""

    def sent(pin: str) -> dict[str, Any]:
        secret = _SECRET.format(pin=pin)

        def filled(value: Any) -> Any:
            if isinstance(value, list):
                return [filled(item) for item in value]
            return secret if value == "{secret}" else value

        return {**_SCOPE, "agent": "a", **{k: filled(v) for k, v in body.items()}}

    row = stored(op_name, sent("4471"))
    assert row == stored(op_name, sent("9052")) and WITHHELD_KEY in row
    assert _confirmed(row, sent) == []


def _filled(value: Any, secret: str) -> Any:
    """`value` with each `{secret}` in it, at any depth, replaced by `secret`."""
    if isinstance(value, dict):
        return {key: _filled(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_filled(item, secret) for item in value]
    return secret if value == "{secret}" else value


_ASKED = {
    "question": "{secret}",
    "context": "{secret}",
    "options": [{"id": "a", "label": "{secret}", "why": "{secret}"}, {"id": "b", "label": "wait"}],
    "recommended": "a",
    "recommended_reason": "{secret}",
    "links": {"files": ["{secret}"]},
}
_ANSWERED = {"question_id": "q1", "choice": "other", "text": "{secret}", "note": "{secret}"}


@pytest.mark.parametrize(
    ("op_name", "body"), [("question.ask", _ASKED), ("question.answer", _ANSWERED)]
)
def test_a_question_or_its_answer_leaves_no_guess_to_confirm(
    stored: Stored, op_name: str, body: dict[str, Any]
) -> None:
    """Fails when the row of a question or of its answer, whose texts the question stores
    masked and the answer writes as a decision's outcome and reasoning, holds a digest of
    a PIN in them or of the call, or differs with the PIN; or when the audit row of an
    answer does."""

    def sent(pin: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", **_filled(body, _SECRET.format(pin=pin))}

    row = stored(op_name, sent("4471"))
    assert row == stored(op_name, sent("9052")) and WITHHELD_KEY in row
    assert _confirmed(row, sent) == []
    model = OPERATIONS_BY_NAME[op_name].input_model
    subjects = [input_subject(model.model_validate(sent(pin))) for pin in ("4471", "9052")]
    assert subjects[0] == subjects[1]
    if op_name == "question.answer":
        length = {"chars": len(_SECRET.format(pin="4471"))}
        assert (subjects[0]["text"], subjects[0]["note"]) == (length, length)


def _snapshot(text: str) -> dict[str, Any]:
    """A `namespace.restore` payload whose one memory holds `text`."""
    row = {
        "memory_id": "00000000-0000-4000-8000-000000000001",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "memory_key": "door",
        "memory_type": "semantic",
        "value": text,
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
    }
    return {
        "snapshot_id": "00000000-0000-4000-8000-000000000002",
        "org": "acme",
        "source_namespace": "team",
        "created_at": "2026-01-01T00:00:00Z",
        "memory_count": 1,
        "type_count": 0,
        "grant_count": 0,
        "audit_tail_count": 0,
        "include_embeddings": False,
        "memories": [row],
        "types": [],
        "grants": [],
        "audit_tail": [],
    }


# `text` in the shape a field takes, by its name: a field not named holds the text itself.
_SHAPES: dict[str, Callable[[str], Any]] = {
    "entries": lambda text: [{"memory_key": "door", "value": text}],
    "messages": lambda text: [{"role": "user", "content": text}],
    "external": lambda text: [{"label": text, "address": "https://wiki.example", "state": "read"}],
    "plan": lambda text: [{"item": "i1", "action": "revise", "target": {}, "value": text}],
    "payload": _snapshot,
    "original_bytes_b64": lambda text: base64.b64encode(text.encode()).decode(),
    "relations": lambda text: [["door", "opens with", text]],
    "fields": lambda text: {"outcome": text},
    "alternatives": lambda text: [text],
    "evidence_refs": lambda text: [text],
    "steps": lambda text: [text, "lock the door"],
    "metadata": lambda text: {"note": text},
    "graph": lambda text: {"nodes": [{"id": "n1", "text": text}]},
    "reflection": lambda text: {"what_worked": [text]},
    "clusters": lambda text: [
        {
            "cluster_hash": "a" * 64,
            "canonical_key": "door",
            "canonical_value": text,
            "members": [
                {"memory_key": key, "memory_id": key, "content_sha256": "b" * 64}
                for key in ("door-1", "door-2")
            ],
        }
    ],
    "citations": lambda text: [{"ref": {"key": "door.md", "version": 1}, "quote": text}],
    "options": lambda text: [{"id": "a", "label": text}, {"id": "b", "label": "wait"}],
    "links": lambda text: {"files": [text]},
    "summary": lambda text: {"done": text},
    "checks": lambda text: [{"name": "pytest", "result": "pass", "command": text}],
    "commits": lambda text: [{"sha": "c" * 40, "subject": text}],
}
# Where an entry of a field holds the text another way than `_SHAPES` gives it.
_OP_SHAPES: dict[tuple[str, str], Callable[[str], Any]] = {
    ("memory.import", "entries"): lambda text: [{"value": text}],
    ("knowledge.bulk_add", "entries"): lambda text: [
        {"source_uri": "notes/door.md", "content": text}
    ],
}


def _shaped(op_name: str, field: str, text: str) -> Any:
    """`text` in a shape the field of the op's input accepts."""
    shape = _OP_SHAPES.get((op_name, field)) or _SHAPES.get(field) or (lambda text: text)
    return shape(text)


# Each field an input marks `LedgerWithheld`, and which values its mark withholds:
# `always` every one (`LEDGER_WITHHELD`: the call cannot tell what the store withholds),
# and `high` one that reads as high.
_WITHHELD: list[tuple[str, str, str]] = [
    ("conversation.append", "content", "high"),
    ("conversation.create", "title", "high"),
    ("conversation.import", "content", "high"),
    ("conversation.save_message", "content", "high"),
    ("conversation.update", "title", "high"),
    ("decision.outcome", "realized_outcome", "always"),
    ("decision.record", "alternatives", "always"),
    ("decision.record", "category", "always"),
    ("decision.record", "outcome", "always"),
    ("decision.record", "reasoning", "always"),
    ("decision.record", "scenario", "always"),
    ("decision.review", "fields", "always"),
    ("decision.review", "note", "always"),
    ("decision.review", "reason", "always"),
    ("experiment.record", "conditions", "always"),
    ("experiment.record", "evidence_refs", "always"),
    ("experiment.record", "name", "always"),
    ("experiment.record", "result", "always"),
    ("experiment.record", "tried", "always"),
    ("hypothesis.record", "claim", "always"),
    ("hypothesis.record", "name", "always"),
    ("hypothesis.record", "rationale", "always"),
    ("hypothesis.record", "refutation_criterion", "always"),
    ("knowledge.add", "content", "always"),
    ("knowledge.add", "description", "always"),
    ("knowledge.add", "original_bytes_b64", "always"),
    ("knowledge.add", "title", "always"),
    ("knowledge.bulk_add", "entries", "always"),
    ("knowledge.corrections.cancel", "reason", "high"),
    ("knowledge.corrections.checkpoint", "external", "high"),
    ("knowledge.corrections.checkpoint", "reason", "high"),
    ("knowledge.corrections.close", "plan", "always"),
    ("knowledge.corrections.close", "reason", "high"),
    ("knowledge.ingest", "description", "always"),
    ("knowledge.ingest", "title", "always"),
    ("knowledge.update_metadata", "description", "always"),
    ("knowledge.update_metadata", "title", "always"),
    ("knowledge.upsert", "content", "always"),
    ("knowledge.upsert", "description", "always"),
    ("knowledge.upsert", "original_bytes_b64", "always"),
    ("knowledge.upsert", "title", "always"),
    ("learnings.review", "reason", "always"),
    ("learnings.review", "value", "always"),
    ("memory.amend", "value", "always"),
    ("memory.append_batch", "entries", "always"),
    ("memory.bulk_set", "entries", "always"),
    ("memory.consolidate_apply", "clusters", "always"),
    ("memory.import", "entries", "always"),
    ("memory.import_curated", "content", "always"),
    ("memory.move", "value", "always"),
    ("memory.pin", "citations", "always"),
    ("memory.pin", "expire_reason", "always"),
    ("memory.pin", "relations", "always"),
    ("memory.pin", "value", "always"),
    ("memory.set", "citations", "always"),
    ("memory.set", "expire_reason", "always"),
    ("memory.set", "relations", "always"),
    ("memory.set", "value", "always"),
    ("memory.set_aside", "note", "high"),
    ("memory.set_from_messages", "messages", "high"),
    ("memory.update", "relations", "always"),
    ("memory.update", "value", "always"),
    ("memory.update_by_id", "relations", "always"),
    ("memory.update_by_id", "value", "always"),
    ("namespace.restore", "payload", "always"),
    ("procedure.add", "graph", "always"),
    ("procedure.add", "metadata", "always"),
    ("procedure.add", "situation", "always"),
    ("procedure.add", "steps", "always"),
    ("procedure.fork", "reason", "always"),
    ("procedure.revise", "graph", "always"),
    ("procedure.revise", "reason", "always"),
    ("profile.append", "addition", "always"),
    ("profile.append", "separator", "always"),
    ("profile.replace", "new", "always"),
    ("profile.replace", "old", "always"),
    ("profile.set", "value", "always"),
    ("question.answer", "note", "always"),
    ("question.answer", "text", "always"),
    ("question.ask", "context", "always"),
    ("question.ask", "links", "always"),
    ("question.ask", "options", "always"),
    ("question.ask", "question", "always"),
    ("question.ask", "recommended_reason", "always"),
    ("requirement.record", "exception", "always"),
    ("requirement.record", "name", "always"),
    ("requirement.record", "rationale", "always"),
    ("requirement.record", "source", "always"),
    ("requirement.record", "statement", "always"),
    ("run.complete", "checks", "always"),
    ("run.complete", "commits", "always"),
    ("run.complete", "final_response", "always"),
    ("run.complete", "metadata", "always"),
    ("run.complete", "reflection", "always"),
    ("run.complete", "summary", "always"),
]
_WITHHELD_IDS = [f"{op}:{field}" for op, field, _ in _WITHHELD]


def _marks(op_name: str, field: str) -> list[LedgerWithheld]:
    info = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field]
    return [m for m in info.metadata if isinstance(m, LedgerWithheld)]


def test_every_field_an_input_marks_ledger_withheld_is_listed() -> None:
    """Fails when an op's input gains or loses a `LedgerWithheld` field this file does not
    list, or a listed field's mark withholds other values than the list says."""
    marked = sorted(
        (op.name, name)
        for op in ALL_OPERATIONS
        for name, info in op.input_model.model_fields.items()
        if any(isinstance(m, LedgerWithheld) for m in info.metadata)
    )
    assert marked == sorted((op_name, field) for op_name, field, _ in _WITHHELD)
    for op_name, field, kind in _WITHHELD:
        marks = _marks(op_name, field)
        assert (marks == [LEDGER_WITHHELD]) is (kind == "always"), (op_name, field)


# What an op whose handler writes a memory value or a decision record takes besides its
# texts, by field name, with why the ledger row may keep it: no field named here holds
# text a secret's screen or the `high` tier keeps from a reader of the row. The identity
# keys, which are columns of the row, and a field named for a SHA-256, which the ledger
# leaves out, need no entry.
_KEYS = "a key or an id of a row, a candidate, an offer, a correction or a question"
_NOT_A_TEXT: dict[str, str] = {
    **dict.fromkeys(
        (
            "memory_key",
            "from_key",
            "to_key",
            "memory_id",
            "caused_by",
            "influenced_by",
            "depends_on",
            "supersedes",
            "derived_from",
            "memories_used",
            "memories_misled",
            "memories_likely_used",
            "memories_delivered",
            "recalled_keys",
            "candidate_id",
            "offer_id",
            "correction_id",
            "question_id",
        ),
        _KEYS,
    ),
    "used_versions": "the version of each used row",
    "tests": "the key of each hypothesis tested, with an outcome word",
    "name": "a procedure's name, which its memory key is made of",
    "new_name": "a procedure's new name, which its memory key is made of",
    "label": "a profile section's name, which is its memory key",
    "audience": "who reads the answer: a group, a person, `everyone` or `public`",
    "from_org": "the org a procedure is forked from",
    "from_namespace": "the namespace a procedure is forked from",
    "tags": "a label the row carries beside its value",
    "extra_tags": "a label each imported row carries beside its value",
    "entities": "a name the row is found by beside its value",
    "memory_type": "the row's type",
    "files": "a repository path the row governs",
    "source_resource_id": "the path, document id or URL the row was taken from",
    "source_trace": "the write's provenance tag (`conversation:<id>`)",
    "source_uri": "the URI of the imported document",
    "source_class": "a source class a call may declare (`external`, `imported`)",
    "decision_maker": "who decided, a person or an agent",
    "approver": "the label a promotion records as its approver",
    "choice": "an option id, `recommended` or `other`",
    "answered_via": "how the person answered (`in_session`)",
}


def _holds_text(annotation: Any, seen: frozenset[type] = frozenset()) -> bool:
    """Whether a field of `annotation` can hold text: a string other than a fixed word, or
    an object, a list or a model that can hold one."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _holds_text(get_args(annotation)[0], seen)
    if origin is Literal:
        return False
    if annotation in (str, Any, dict, list):
        return True
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return False
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation not in seen and any(
            _holds_text(info.annotation, seen | {annotation})
            for info in annotation.model_fields.values()
        )
    return any(_holds_text(arg, seen) for arg in get_args(annotation) if arg is not Ellipsis)


def _memory_writers() -> dict[str, tuple[str, ...]]:
    """Each op whose handler reaches `handle_memory_set` or `handle_decision_record`, read
    from the source however many calls down, with a shortest chain of calls to one."""
    found = paths_to(
        [op.handler for op in ALL_OPERATIONS], {handle_memory_set, handle_decision_record}
    )
    return {op.name: found[op.handler] for op in ALL_OPERATIONS if op.handler in found}


def test_every_text_a_memory_or_decision_write_takes_is_withheld() -> None:
    """Fails when an op whose handler writes a memory value or a decision record takes a
    field that can hold text, which its handler can write into the value or the record,
    and neither marks it `LedgerWithheld` nor names it in `_NOT_A_TEXT`; or when
    `_NOT_A_TEXT` names a field no such op takes unmarked."""
    writers = _memory_writers()
    assert {"memory.set", "decision.record", "question.answer", "run.complete"} <= set(writers)
    unmarked: dict[str, list[str]] = {}
    for op_name in sorted(writers):
        fields = OPERATIONS_BY_NAME[op_name].input_model.model_fields
        for field, info in fields.items():
            if field in IDENTITY_KEYS or names_a_hash(field) or not _holds_text(info.annotation):
                continue
            if not any(isinstance(m, LedgerWithheld) for m in info.metadata):
                unmarked.setdefault(field, []).append(op_name)
    assert {f: ops for f, ops in unmarked.items() if f not in _NOT_A_TEXT} == {}
    assert sorted(set(_NOT_A_TEXT) - set(unmarked)) == []


@pytest.mark.parametrize(("op_name", "field", "kind"), _WITHHELD, ids=_WITHHELD_IDS)
def test_each_shape_sent_is_one_its_field_accepts(op_name: str, field: str, kind: str) -> None:
    """Fails when this file sends a marked field a text in a shape its model refuses, so a
    case below would test a call no client can make."""
    info = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field]
    accepts = TypeAdapter(Annotated[(info.annotation, *info.metadata)])
    for text in (_SECRET.format(pin="4471"), *_PLAIN):
        accepts.validate_python(_shaped(op_name, field, text))


@pytest.mark.parametrize("restricted", [False, True], ids=["open", "restricted"])
@pytest.mark.parametrize(("op_name", "field", "kind"), _WITHHELD, ids=_WITHHELD_IDS)
def test_the_row_of_a_call_is_the_same_whatever_its_withheld_text_holds(
    stored: Stored,
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    field: str,
    kind: str,
    restricted: bool,
) -> None:
    """Fails when the row of a call whose marked field holds a PIN differs with the PIN,
    keeps a digest of the PIN's text or of the call, or names the field other than by its
    length; or when a mark that withholds only high text withholds a plain one. In a
    restricted namespace, whose redaction removes every text first and keeps no length,
    fails when the row differs with the PIN or keeps a digest of it (a write's
    `relations`, which the redaction keeps)."""
    if restricted:
        monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda o, n: True)

    def sent(text: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", field: _shaped(op_name, field, text)}

    def body(pin: str) -> dict[str, Any]:
        return sent(_SECRET.format(pin=pin))

    row = stored(op_name, body("4471"))
    assert row == stored(op_name, body("9052"))
    assert _confirmed(row, body) == []
    assert field not in row
    if restricted:
        return
    assert field in _withheld_lengths(row)
    plain = [stored(op_name, sent(text)) for text in _PLAIN]
    if kind == "always":
        assert plain[0] == plain[1] and WITHHELD_KEY in plain[0]
    else:
        assert plain[0]["_sha256"] != plain[1]["_sha256"] and WITHHELD_KEY not in plain[0]


def test_a_text_too_long_to_read_is_withheld_unread(stored: Stored) -> None:
    """Fails when a value longer than the mark reads keeps its digest, or when one at that
    length loses it."""

    def row(chars: int) -> dict[str, str]:
        return stored("conversation.append", {**_SCOPE, "agent": "a", "content": "a" * chars})

    assert row(WITHHELD_READ_CHARS + 1)[WITHHELD_KEY] == f"content={WITHHELD_READ_CHARS + 1}"
    assert WITHHELD_KEY not in row(WITHHELD_READ_CHARS)


def test_a_check_that_fails_withholds_the_text(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mark whose check raises keeps the digest of the text it could not
    read."""

    def broken(value: Any) -> bool:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(models_common, "holds_high_text", broken)
    row = stored("conversation.append", {**_SCOPE, "agent": "a", "content": _PLAIN[0]})
    assert row[WITHHELD_KEY] == f"content={len(_PLAIN[0])}"


def test_a_restricted_namespace_keeps_no_prompt_key_of_a_withheld_text(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row of a capture addressed at a restricted namespace, whose redaction
    already left the transcript out, keeps the prompt keys of a transcript that reads high,
    or loses them for a plain one."""
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda org, ns: True)
    answer = {"extract_prompt_keys": ["d" * 64]}

    def row(text: str) -> dict[str, str]:
        messages = [{"role": "user", "content": text}]
        return stored(
            "memory.set_from_messages", {**_SCOPE, "agent": "a", "messages": messages}, answer
        )

    assert "out_extract_prompt_keys" not in row(_SECRET.format(pin="4471"))
    assert "d" * 64 in row(_PLAIN[0])["out_extract_prompt_keys"]


def test_a_capture_of_a_high_transcript_keeps_no_prompt_key(stored: Stored) -> None:
    """Fails when the row of a `memory.set_from_messages` call whose transcript reads high
    keeps the SHA-256 keys of the extractor prompts, which hold the transcript."""
    messages = [{"role": "user", "content": _SECRET.format(pin="4471")}]
    answer = {"extract_prompt_keys": ["d" * 64]}
    row = stored("memory.set_from_messages", {**_SCOPE, "agent": "a", "messages": messages}, answer)
    assert "out_extract_prompt_keys" not in row
    plain = [{"role": "user", "content": _PLAIN[0]}]
    kept = stored("memory.set_from_messages", {**_SCOPE, "agent": "a", "messages": plain}, answer)
    assert "d" * 64 in kept["out_extract_prompt_keys"]


def test_a_pin_split_across_two_messages_is_withheld(stored: Stored) -> None:
    """Fails when a transcript that states a PIN's label in one message and the PIN in the
    next keeps a digest of either: the check reads the texts under one key together, never
    the keys between them."""

    def body(pin: str) -> dict[str, Any]:
        messages = [{"role": "user", "content": "Door PIN:"}, {"role": "user", "content": pin}]
        return {**_SCOPE, "agent": "a", "messages": messages}

    assert holds_high_text(body("4471")["messages"])
    row = stored("memory.set_from_messages", body("4471"))
    assert "messages" in _withheld_lengths(row) and row == stored(
        "memory.set_from_messages", body("9052")
    )
    assert holds_high_text({"badge_pin": "4471"})
    assert not holds_high_text([{"role": "user", "content": t} for t in _PLAIN])


_ANSWER_HASHES = sorted(
    op.name for op in ALL_OPERATIONS if "content_sha256" in op.output_model.model_fields
)


@pytest.mark.parametrize("op_name", _ANSWER_HASHES)
def test_an_answer_hash_is_kept_for_skill_get_alone(stored: Stored, op_name: str) -> None:
    """Fails when the row of an op whose answer holds `content_sha256` keeps it, but for
    `skill.get`, whose fetch census reads it: on the row of a `memory.get` or a write, any
    viewer's `policy.check` would compare a guess with the hash of a value they may not
    read."""
    full = sha256_value(_SECRET.format(pin="4471"))
    row = stored(op_name, {**_SCOPE, "agent": "a"}, {"content_sha256": full})
    assert (row.get("out_content_sha256") == full) is (op_name == "skill.get")
    assert op_name == "skill.get" or full not in row.values()


def _members(annotation: Any) -> list[Any]:
    """The types `annotation` allows, out of `Annotated` and unions, None left out."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _members(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return [m for a in get_args(annotation) if a is not type(None) for m in _members(a)]
    return [annotation]


def _held_models(annotation: Any) -> Iterator[tuple[type[BaseModel], tuple[str, ...]]]:
    """Each model `annotation` holds, with the steps to it: `[]` an item of a list, `{}`
    a value of an object."""
    for member in _members(annotation):
        origin = get_origin(member)
        if origin in (list, tuple, set, frozenset):
            for model, steps in _held_models(get_args(member)[0]):
                yield model, ("[]", *steps)
        elif origin is dict:
            for model, steps in _held_models(get_args(member)[1]):
                yield model, ("{}", *steps)
        elif isinstance(member, type) and issubclass(member, BaseModel):
            yield member, ()


def _hash_paths(
    model: type[BaseModel], seen: tuple[type[BaseModel], ...] = ()
) -> Iterator[tuple[str, ...]]:
    """The path to each field named for a SHA-256 that `model` reads, at any depth."""
    for name, info in model.model_fields.items():
        if name.endswith("sha256"):
            yield (name,)
            continue
        for inner, steps in _held_models(info.annotation):
            if inner not in seen:
                for rest in _hash_paths(inner, (*seen, model)):
                    yield (name, *steps, *rest)


def _sent_at(path: tuple[str, ...], sha: str) -> Any:
    """A call's JSON holding `sha` at `path`."""
    if not path:
        return sha
    step, *rest = path
    inner = _sent_at(tuple(rest), sha)
    return [inner] if step == "[]" else {"k": inner} if step == "{}" else {step: inner}


_HASH_ARGUMENTS = sorted(
    (op.name, path) for op in ALL_OPERATIONS for path in _hash_paths(op.input_model)
)


@pytest.mark.parametrize(
    ("op_name", "path"),
    _HASH_ARGUMENTS,
    ids=[f"{op}:{'.'.join(path)}" for op, path in _HASH_ARGUMENTS],
)
def test_an_argument_named_for_a_hash_is_left_out(
    stored: Stored, op_name: str, path: tuple[str, ...]
) -> None:
    """Fails when the row of a call keeps, or digests, an argument named for a SHA-256 at
    any depth (`memory.verify`'s `if_match_sha256`, `conflicts.bulk_accept`'s
    `items[].memory_sha256`): it holds the hash the server answered of a stored text,
    which a reader who guesses the text computes too."""

    def body(pin: str) -> dict[str, Any]:
        sha = sha256_value(_SECRET.format(pin=pin))
        return {**_SCOPE, "agent": "a", "memory_key": "door", **_sent_at(path, sha)}

    row = stored(op_name, body("4471"))
    assert len(path) > 1 or path[0] not in row
    assert row == stored(op_name, body("9052"))
    assert _confirmed(row, body) == []


def test_memory_verify_keeps_no_trace_of_the_hash_it_checks(stored: Stored) -> None:
    """Fails when the row of a `memory.verify` holds its `if_match_sha256` or a digest of
    a call that holds it, so a viewer could confirm the value a guess hashes to."""

    def body(pin: str) -> dict[str, Any]:
        sha = sha256_value(_SECRET.format(pin=pin))
        return {**_SCOPE, "agent": "a", "memory_key": "door", "if_match_sha256": sha}

    row = stored("memory.verify", body("4471"))
    assert row == stored("memory.verify", body("9052")) and _confirmed(row, body) == []
    assert row["memory_key"] == "door"
    assert row["_sha256"] == _outsider_digest({"memory_key": "door"})


def test_an_outcome_is_kept_as_a_word_only_where_the_op_declares_one(stored: Stored) -> None:
    """Fails when the row keeps a caller's `outcome` text verbatim, as it keeps
    `memory.outcome`'s word, or renders an `outcome` that is not a text
    (`task.complete`'s object)."""
    assert (
        stored("memory.outcome", {**_SCOPE, "memory_key": "k", "outcome": "used"})["outcome"]
        == "used"
    )
    text = _SECRET.format(pin="4471")
    assert project_args({"outcome": text}, None)["outcome"] == _outsider_text_digest(text)
    record = stored("decision.record", {**_SCOPE, "agent": "a", "category": "c", "outcome": text})
    assert "outcome" not in record and "outcome" in _withheld_lengths(record)
    task = stored("task.complete", {**_SCOPE, "task_id": "t1", "outcome": {"result": text}})
    assert "outcome" not in task


def _placeholder(annotation: Any) -> Any:
    """A value of `annotation`'s type for a field a test does not care about."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _placeholder(get_args(annotation)[0])
    if origin is Literal:
        return get_args(annotation)[0]
    if origin in (Union, UnionType):
        return _placeholder(next(a for a in get_args(annotation) if a is not type(None)))
    if origin in (list, tuple, set, frozenset):
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return _built(annotation, {})
        if issubclass(annotation, Enum):
            return next(iter(annotation))
        if issubclass(annotation, datetime):
            return datetime(2026, 1, 1, tzinfo=UTC)
        for kind, value in ((bool, False), (int, 1), (float, 1.0)):
            if issubclass(annotation, kind):
                return value
    return "x"


def _built(model: type[BaseModel], given: dict[str, Any]) -> BaseModel:
    """An instance of `model` holding `given` and a placeholder in every other field it
    needs, unvalidated: what an audit subject builder reads from an input or an answer."""
    needed = {
        name: _placeholder(info.annotation)
        for name, info in model.model_fields.items()
        if info.is_required() and name not in given
    }
    return model.model_construct(**needed, **given)


def _audit_subject_of(op_name: str, given: dict[str, Any], sha: str) -> dict[str, Any]:
    """The audit subject a call of `op_name` holding `given` gets, by the builder the op
    declares or else `audit.input_subject`, over an answer whose every field named for a
    SHA-256 holds `sha` (a review's hashes before and after)."""
    op = OPERATIONS_BY_NAME[op_name]
    assert op.audit, op_name
    inp = _built(op.input_model, {**_SCOPE, **given})
    if op.audit_subject is None:
        return input_subject(inp)
    hashes = {name: sha for name in op.output_model.model_fields if name.endswith("sha256")}
    return op.audit_subject(inp, _built(op.output_model, hashes).model_dump(mode="json"))


def _holds(subject: dict[str, Any], sha: str) -> bool:
    """Whether `subject` holds `sha`, or the hash of it as a value or a text."""
    text = json.dumps(subject, default=str)
    return any(
        h in text for h in (sha, sha256_value(sha), hashlib.sha256(sha.encode()).hexdigest())
    )


# An input of each op whose audit row is built from it, with a PIN in one marked field.
_AUDITED: list[tuple[str, str, dict[str, Any]]] = [
    ("decision.record", "scenario", {"category": "c", "reasoning": "r", "outcome": "o"}),
    ("decision.review", "fields", {"memory_id": "m1", "action": "correct"}),
    ("knowledge.update_metadata", "title", {"source_uri": "notes/door.md"}),
    ("memory.import_curated", "content", {}),
    ("memory.move", "value", {"from_key": "a", "to_key": "b"}),
    ("namespace.restore", "payload", {"target_namespace": "dst"}),
]


@pytest.mark.parametrize(("op_name", "field", "rest"), _AUDITED, ids=[a[0] for a in _AUDITED])
def test_an_audit_row_keeps_nothing_of_a_marked_field_but_its_length(
    op_name: str, field: str, rest: dict[str, Any]
) -> None:
    """Fails when the audit subject of a call, by the path the op takes, keeps the text of
    a field the op marks `LedgerWithheld`, a hash of it or the hash its answer states of
    it (`decision.review`'s `sha256_before`): any viewer of the namespace reads
    `audit.list`."""
    text = _SECRET.format(pin="4471")
    sent = _shaped(op_name, field, text)
    if not isinstance(sent, str):
        model = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field].annotation
        sent = TypeAdapter(model).validate_python(sent)
    subject = _audit_subject_of(op_name, {**rest, field: sent}, sha256_value(text))
    assert subject and text not in json.dumps(subject, default=str)
    assert not _holds(subject, sha256_value(text))
    if OPERATIONS_BY_NAME[op_name].audit_subject is None and isinstance(sent, str):
        assert subject[field] == {"chars": len(text)}


def _value_at(annotation: Any, path: tuple[str, ...], sha: str) -> Any:
    """A value of `annotation`, models built as `_built` builds them, holding `sha` at
    `path`: at its end, in a map of ids to hashes (`approved_sha256`) where the field
    takes one."""
    if not path:
        maps = any(get_origin(member) is dict for member in _members(annotation))
        return {"m1": sha} if maps else sha
    step, *rest = path
    for member in _members(annotation):
        origin = get_origin(member)
        if step == "[]" and origin in (list, tuple, set, frozenset):
            return [_value_at(get_args(member)[0], tuple(rest), sha)]
        if step == "{}" and origin is dict:
            return {"k": _value_at(get_args(member)[1], tuple(rest), sha)}
        if (
            isinstance(member, type)
            and issubclass(member, BaseModel)
            and step in member.model_fields
        ):
            inner = _value_at(member.model_fields[step].annotation, tuple(rest), sha)
            return _built(member, {step: inner})
    raise AssertionError(f"no {step!r} in {annotation!r}")


_AUDITED_HASHES = sorted(
    (op.name, path) for op in ALL_OPERATIONS if op.audit for path in _hash_paths(op.input_model)
)


@pytest.mark.parametrize(
    ("op_name", "path"),
    _AUDITED_HASHES,
    ids=[f"{op}:{'.'.join(path)}" for op, path in _AUDITED_HASHES],
)
def test_an_audit_row_keeps_no_hash_an_argument_or_the_answer_names(
    op_name: str, path: tuple[str, ...]
) -> None:
    """Fails when the audit subject of an audited op differs with an argument named for a
    SHA-256 at any depth (`memory.verify`'s `if_match_sha256`, `conflicts.bulk_accept`'s
    `items[].memory_sha256`, digested with its list), or with a hash its answer states
    (`decision.review`'s, a suite result's `content_sha256`), or holds such a hash or a
    hash of it: each is the hash of a stored text, which a viewer tests guesses against
    through `audit.list`."""
    model = OPERATIONS_BY_NAME[op_name].input_model

    def subject(pin: str) -> dict[str, Any]:
        sha = sha256_value(_SECRET.format(pin=pin))
        field, *rest = path
        given = {field: _value_at(model.model_fields[field].annotation, tuple(rest), sha)}
        return _audit_subject_of(op_name, given, sha)

    assert subject("4471") and subject("4471") == subject("9052")
    assert not _holds(subject("4471"), sha256_value(_SECRET.format(pin="4471")))


def test_a_receipt_keeps_no_hash_of_a_high_row() -> None:
    """Fails when a write's audit receipt keeps the hash of a `high` row, by its column or
    its tag, or loses the hash of another."""
    full = sha256_value(_SECRET.format(pin="4471"))
    assert receipt_hash({"content_sha256": full, "sensitivity": "high", "tags": []}) == {}
    assert receipt_hash({"content_sha256": full, "tags": ["sensitivity:high"]}) == {}
    plain = {"content_sha256": full, "sensitivity": "medium", "tags": ["x"]}
    assert receipt_hash(plain) == {"content_sha256": full}


@pytest.mark.parametrize(
    ("op_name", "body"),
    [
        ("memory.set", {**_SCOPE, "agent": "a", "memory_key": "door", "value": "{secret}"}),
        ("knowledge.add", {**_SCOPE, "source_uri": "notes/door.md", "content": "{secret}"}),
    ],
)
def test_the_gate_judges_a_call_by_the_map_its_row_stores(
    stored: Stored, op_name: str, body: dict[str, Any]
) -> None:
    """Fails when the context a rule's leaves read (`$args`) holds the withheld text or
    differs with it, or holds another digest than the row of the same call."""
    op = OPERATIONS_BY_NAME[op_name]

    def sent(pin: str) -> dict[str, Any]:
        secret = _SECRET.format(pin=pin)
        return {k: secret if v == "{secret}" else v for k, v in body.items()}

    judged = [policy_gate.context_for(op, _IDENTITY, sent(pin)).args for pin in ("4471", "9052")]
    assert judged[0] == judged[1] and WITHHELD_KEY in judged[0]
    assert not {"value", "content"} & judged[0].keys()
    row = stored(op_name, sent("4471"))
    assert judged[0]["_sha256"] == row["_sha256"]


def test_the_row_of_a_dry_run_holds_nothing_of_the_withheld_text(stored: Stored) -> None:
    """Fails when the row of a `policy.check` call that judges a `memory.set` of a high
    value differs with the value or holds a digest of it."""

    def body(pin: str) -> dict[str, Any]:
        judged = {"memory_key": "door", "value": _SECRET.format(pin=pin)}
        return {**_SCOPE, "operation": "memory.set", "args": judged}

    row = stored("policy.check", body("4471"))
    assert row == stored("policy.check", body("9052")) and "_sha256" in row
    assert _confirmed(row, body) == []


async def test_a_dry_run_compares_the_digest_the_gate_compares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `policy.check` binds a leaf that compares `_sha256` to a digest that
    changes with a high value of the call it is sent, or to another digest than the row
    of that call stores."""
    bound: list[Any] = []

    class _Trace:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            bound.append((params or {}).get("p_av0"))
            return [{"protected_history": 0, "n": 0}]

    async def flush_now() -> None:
        return None

    monkeypatch.setattr(ch_core, "get_client", lambda: _Trace())
    monkeypatch.setattr(events, "get_emitter", lambda: SimpleNamespace(flush_now=flush_now))
    monkeypatch.setattr(settings, "policy_mode", "enforce")
    rule = {
        "policy_id": "once",
        "effect": "forbid",
        "actions": ["memory.set"],
        "condition": {
            "op": "formerly",
            "within": "1h",
            "operation": ["memory.set"],
            "args_equal": {"_sha256": "$args._sha256"},
        },
    }
    rest = {**_SCOPE, "agent": "a", "memory_key": "door"}
    for pin in ("4471", "9052"):
        await history_policy_ops.handle_policy_check(
            PolicyCheckInput(
                org="acme",
                namespace="team",
                operation="memory.set",
                args={**rest, "value": _SECRET.format(pin=pin)},
                rules=[rule],
            )
        )
    assert len(bound) == 2 and bound[0] == bound[1]
    assert bound[0] == project_args(rest, OPERATIONS_BY_NAME["memory.set"].input_model)["_sha256"]


async def test_the_ledger_row_of_a_high_memory_write_reads_back_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row a `memory.set` of a high value writes to `loom.agent_events`,
    read back from the insert, differs from the row the call should write in any column,
    or holds anything of the value."""
    ch = RecordingCH().install(monkeypatch, "server.observability.events")
    emitter = EventEmitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)
    value = _SECRET.format(pin="4471")
    full = sha256_value(value)
    answer = {"memory_id": "m1", "content_sha256": full}
    before = datetime.now(UTC)
    ledger.emit_agent_event(
        op_name="memory.set",
        identity=_IDENTITY,
        request_id="req-1",
        latency_ms=12,
        success=True,
        error_code="",
        raw_args={**_SCOPE, "agent": "a", "memory_key": "door", "value": value},
        result=answer,
        memory_key="door",
        transport="http",
        slo_class="interactive",
        budget_ms=500,
    )
    await emitter.flush_now()
    (row,) = ch.inserted("agent_events")
    assert before <= row["ts"] <= datetime.now(UTC)
    assert row == {
        **stamps(),
        "ts": row["ts"],
        **_IDENTITY,
        "run_id": "",
        "operation": "memory.set",
        "request_id": "req-1",
        "trace_id": "",
        "latency_ms": 12,
        "input_tokens": 0,
        "output_tokens": 0,
        "embedding_tokens": 0,
        "upstream_cost_usd": 0.0,
        "bytes_written": 0,
        "success": True,
        "error_code": "",
        "memory_key": "door",
        "impersonated_by": "",
        "subject": "",
        "kind": "request",
        "args": {
            "_sha256": _outsider_digest({"memory_key": "door"}),
            WITHHELD_KEY: f"value={len(value)}",
            "memory_key": "door",
            "out_memory_id": "m1",
            "consumer_source": "class",
        },
        "model": "",
        "llm_calls": 0,
        "transport": "http",
        "slo_class": "interactive",
        "status_class": "ok",
        "budget_ms": 500,
        "mirror_marked": 0,
        # The estimated tokens of the answer: a count, nothing of the value.
        "response_tokens": estimate_value(answer),
        "prompt_id": "",
        "tool_call_id": "",
        "bot": "",
        "audience": "",
        "unpriced_calls": 0,
        "cost_by_model": [],
        # No token, no `consumer` argument: the class of no subject, and no traffic class.
        "consumer": "anonymous",
        "traffic_class": "",
    }
    assert "4471" not in json.dumps(row, default=str) and full not in json.dumps(row, default=str)
