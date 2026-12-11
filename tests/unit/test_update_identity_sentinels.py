"""memory.update resolves its key with `agent` "*" / "-" and `user_id` /
`session_id` "-" read as unset, as memory.ask does: the SDKs' `Agent.call`
stamps "-" on every call, which must not narrow the key to rows written with
no user and no session."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.api.models_common import _CodeIdentity
from server.knowledge.api.models_reports import KnowledgeReportsSubmitInput
from server.memory.api.models_common import IdentityName, _Identity
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_crud import (
    MemoryGetInput,
    MemoryListInput,
    MemorySetInput,
    MemoryUpdateInput,
)
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryPromoteInput
from server.memory.api.models_observe import ObserveRecordInput
from server.memory.api.models_procedure import ProcedureMatchInput
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import update as update_mod
from server.operations.registry import ALL_OPERATIONS

_SCOPE = {"org": "o", "namespace": "ns", "agent": "a"}
_BOTH = ("user_id", "session_id")

# Why an op outside the code plane declares `user_id` or `session_id` as a plain string:
# the field is no identity a memory row is written or looked up under. Every other op
# that declares one reads an empty value as `-`.
_ANY = "an empty one names any user or session: the key is resolved across the namespace"
_NOT_GIVEN = "an optional filter: an empty one is not given"
_AS_SENT = "an optional filter matched as sent: unset or `*` reads every value"
_CONVERSATION = "the owner of conversation turns and saved messages, stored on their rows"
_DOCUMENT = "the authoring session stamped on a document; the handler stores an empty one as `-`"
_RUN = "the user and session of a run's ledger row; the handler reads an empty one as `-`"
_NO_ROW_IDENTITY: dict[str, str] = {
    "memory.update": _ANY,
    "memory.amend": _ANY,
    "memory.search": _NOT_GIVEN,
    "memory.search_trace": _NOT_GIVEN,
    "memory.changes": _AS_SENT,
    "memory.clear": "the user whose rows a bulk delete removes, matched as sent",
    "memory.export_evidence": _NOT_GIVEN,
    "memory.import_evidence": "the user stamped on evidence chunks; an empty one keeps each chunk's",
    "memory.owner_report": "the user a report is about; an empty one is the caller's own",
    "namespace.inventory": "the user and session a narrowed read scope counts for",
    "policy.check": "a dry run of the policy rules: no row is written or looked up",
    "cost.budget_status": _NOT_GIVEN,
    "cost.summary": _NOT_GIVEN,
    "cost.record_turns": "the user and session of cost rows",
    "conversation.create": _CONVERSATION,
    "conversation.append": _CONVERSATION,
    "conversation.import": _CONVERSATION,
    "conversation.save_message": _CONVERSATION,
    "conversation.unsave_message": _CONVERSATION,
    "conversation.saved_status": _CONVERSATION,
    "conversation.list_saved_messages": _CONVERSATION,
    "conversation.search_saved_messages": _CONVERSATION,
    "conversation.search": _NOT_GIVEN,
    "knowledge.add": _DOCUMENT,
    "knowledge.bulk_add": _DOCUMENT,
    "knowledge.ingest": _DOCUMENT,
    "knowledge.upsert": _DOCUMENT,
    "knowledge.synthesize": "the user whose spend cap the synthesis is checked against",
    "knowledge.source.push_configure": "who configured a source's push, stored on its registration",
    "run.begin": _RUN,
    "run.complete": _RUN,
    "run.grade": _NOT_GIVEN,
    "run.list": _NOT_GIVEN,
}


@pytest.mark.parametrize(
    ("model", "scope", "user", "session"),
    [
        (MemorySetInput, {**_SCOPE, "memory_key": "k", "value": "v"}, "user_id", "session_id"),
        (MemoryGetInput, {**_SCOPE, "memory_key": "k"}, "user_id", "session_id"),
        (MemoryHistoryInput, {**_SCOPE, "memory_key": "k"}, "user_id", "session_id"),
        (MemoryListInput, _SCOPE, "user_id", "session_id"),
        # A model that declares the two fields again keeps the rule.
        (ContextPackInput, _SCOPE, "user_id", "session_id"),
        (MemoryPromoteInput, {**_SCOPE, "memory_key": "k"}, "user_id", "session_id"),
        (
            MemoryCopyToInput,
            {"from_org": "o", "from_namespace": "ns", "memory_key": "k", "to_namespace": "t"},
            "from_user_id",
            "from_session_id",
        ),
        # A model outside the shared one that reads or writes a memory row by its identity.
        (ProcedureMatchInput, {"org": "o", "namespace": "ns", "situation": "s"}, *_BOTH),
        (ObserveRecordInput, {**_SCOPE, "tool_name": "Bash"}, *_BOTH),
        (
            KnowledgeReportsSubmitInput,
            {"org": "o", "namespace": "ns", "kind": "incorrect", "problem": "p"},
            *_BOTH,
        ),
    ],
)
def test_an_empty_user_or_session_is_the_absent_one(
    model: Any, scope: dict[str, Any], user: str, session: str
) -> None:
    """A write that sends an empty `user_id` or `session_id` stores the row under `-`,
    and an op that addresses the row by its identity asks for `-` when it is sent one:
    a read, a promotion, and a copy by the source row's user and session. A write that
    kept the empty string stored a row `memory.history`, which reads a version's user as
    `-`, never listed."""
    sent = model(**scope, **{user: "", session: ""})
    assert (getattr(sent, user), getattr(sent, session)) == ("-", "-")
    named = model(**scope, **{user: "u1", session: " "})
    assert (getattr(named, user), getattr(named, session)) == ("u1", " ")


def test_every_op_reads_an_empty_user_or_session_as_absent_or_says_why_not() -> None:
    """The rule is the field's type. Every op input model that declares `user_id` or
    `session_id`, or a field ending in either, carries it, on the shared identity model
    or not, unless the op is named above with its reason or its model is the code
    plane's, where the user rides along for trace attribution. A model declared again
    with a plain `str` drops the rule and fails here."""
    (rule,) = IdentityName.__metadata__
    plain: dict[str, list[str]] = {}
    for op in ALL_OPERATIONS:
        if issubclass(op.input_model, _CodeIdentity):
            continue
        for name, field in op.input_model.model_fields.items():
            if name.endswith(_BOTH) and rule not in field.metadata:
                plain.setdefault(op.name, []).append(f"{op.input_model.__name__}.{name}")
    unexplained = {op: fields for op, fields in plain.items() if op not in _NO_ROW_IDENTITY}
    assert not unexplained, unexplained
    assert not set(_NO_ROW_IDENTITY) - set(plain), "an exemption names an op with no plain field"
    # An op on the shared identity model is never one of them.
    shared = [
        op.name
        for op in ALL_OPERATIONS
        if issubclass(op.input_model, _Identity) and op.name in _NO_ROW_IDENTITY
    ]
    assert not shared, shared


def test_an_empty_run_id_is_kept() -> None:
    """The rule covers the user and the session only: the run ops read an empty
    `run_id` as sent."""
    assert _Identity(**_SCOPE, run_id="").run_id == ""


async def _resolution_params(**identity: str) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, _sql: str, params: Any = None) -> list[dict[str, Any]]:
            seen.append(params)
            return [{"memory_id": "m"}]

    inp = MemoryUpdateInput(org="o", namespace="ns", memory_key="k", value="v", **identity)
    await update_mod.live_rows_for_key(inp, _CH())
    return seen[0]


@pytest.mark.parametrize(
    "identity",
    [
        {"agent": "-", "user_id": "-", "session_id": "-"},
        {"agent": "*", "user_id": "-", "session_id": "-"},
        {"agent": "", "user_id": "", "session_id": ""},
    ],
)
async def test_the_identity_sentinels_resolve_the_key_namespace_wide(identity):
    params = await _resolution_params(**identity)
    assert not {"agent", "user_id", "session_id"} & params.keys()


async def test_a_user_or_session_star_is_a_literal_value_as_in_ask():
    params = await _resolution_params(user_id="*", session_id="*")
    assert (params["user_id"], params["session_id"]) == ("*", "*")


async def test_a_named_identity_still_narrows_the_key():
    params = await _resolution_params(agent="writer", user_id="u1", session_id="s1")
    assert (params["agent"], params["user_id"], params["session_id"]) == ("writer", "u1", "s1")
