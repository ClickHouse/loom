"""The fields only a person gives, over MCP: a call that sends one is refused with
OP_NOT_ON_MCP before its handler runs, naming the first such field, and the refusal names
where a person gives it, a command naming its namespace and source in full. A never-save
pattern for a whole org or deployment is one: MCP serves the namespace's. An export of
a person's words and items is refused, and the export's other scopes are served."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_feedback, mcp_call, mcp_op
from tests.unit.principals import principal
from tests.unit.test_hidden_op_says_why import _source_call
from tests.unit.test_mcp_listing_budget import _listing

ORG = "acme"
NS = "team"
CHANNEL = "C0123ABCD"


def test_a_channel_confirmation_is_refused_over_mcp_and_names_where_a_person_confirms() -> None:
    """Fails when an agent's confirmation is not refused before the handler, the refusal
    names `members_notified` first, or its text does not name the dashboard list and the
    command."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    given = op.input_model(
        org=ORG, namespace=NS, name="chat", confirm_channels=[CHANNEL], members_notified=True
    )

    refused = asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1"))

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert shown["code"] == "OP_NOT_ON_MCP"
    assert shown["fields"][0] == "confirm_channels"
    assert "Channels waiting for their notice" in shown["instead"]
    assert "--confirm-channel" in shown["instead"]
    assert (
        mcp_op.person_field_refusal(op.name, ("confirm_channels",))["instead"] == (shown["instead"])
    )


def test_a_reads_as_mapping_is_refused_over_mcp_and_names_the_command_to_run() -> None:
    """Fails when an agent's mapping of bot labels is not refused before the handler, the
    refusal names another field first, or its text does not name the command a namespace
    admin runs on their own sign-in."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    given = op.input_model(
        org=ORG, namespace=NS, name="drive", reads_as={"desk": ["group:eng@example.com"]}
    )

    refused = asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1"))

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"][0]) == ("OP_NOT_ON_MCP", "reads_as")
    assert "loom call knowledge.source.update" in shown["instead"]
    # A mapping that adds a target is stored only with its dry run's hash.
    assert "dry_run:=true" in shown["instead"] and "preview_sha256=" in shown["instead"]
    assert shown["instead"] == mcp_op._PERSON_FIELD_INSTEAD["reads_as"]


def test_a_tier_override_reason_is_refused_over_mcp_and_a_tier_alone_is_not() -> None:
    """Fails when an agent can record the override that lets a source of another
    environment tier sync, or when the refusal names no place a namespace admin gives it;
    a tier sent alone reaches the handler, which holds a mismatched source."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    given = op.input_model(
        org=ORG, namespace=NS, name="drive", tier="staging", tier_override_reason="drill"
    )

    refused = asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1"))

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"][0]) == ("OP_NOT_ON_MCP", "tier_override_reason")
    assert "--tier-override-reason" in shown["instead"]
    alone = op.input_model(org=ORG, namespace=NS, name="drive", tier="staging")
    assert asyncio.run(mcp_call._person_field_refusal(1, op, alone, {}, "req-1")) is None


def test_a_terms_attestation_is_refused_over_mcp_and_a_window_alone_is_not() -> None:
    """Fails when an agent can record or withdraw the content owner's permission, which
    lifts a Drive source's limit on keeping copies, or when the refusal names neither the
    dashboard control nor the command an org admin runs; a window sent alone reaches the
    handler."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    for reference in ("contract 12", ""):
        given = op.input_model(
            org=ORG,
            namespace=NS,
            name="drive",
            kind_options={"terms_attestation": {"reference": reference}},
        )

        refused = asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1"))

        assert refused is not None
        shown = refused["result"]["structuredContent"]
        assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["terms_attestation"])
        assert shown["instead"] == mcp_op._PERSON_FIELD_INSTEAD["terms_attestation"]
        assert "Record terms attestation" in shown["instead"]
        assert "--terms-attestation <reference>" in shown["instead"]
    alone = op.input_model(org=ORG, namespace=NS, name="drive", kind_options={"rolling_days": 20})
    assert asyncio.run(mcp_call._person_field_refusal(1, op, alone, {}, "req-1")) is None


_INSTEAD_TEXTS = {
    **mcp_op._PERSON_FIELD_INSTEAD,
    **{f"{op}.{field}": text for (op, field), text in mcp_op._OP_FIELD_INSTEAD.items()},
}


@pytest.mark.parametrize("field", sorted(_INSTEAD_TEXTS))
def test_every_source_command_a_refusal_names_takes_the_namespace_and_the_source(
    field: str,
) -> None:
    """A command without `--namespace` acts on the default namespace's source of that name,
    or none: the person runs what the text says."""
    instead = _INSTEAD_TEXTS[field]
    if "loom knowledge source" in instead:
        assert "--namespace <ns>" in instead and "--name <source>" in instead, field


@pytest.mark.parametrize("scope", ["org", "global"])
def test_a_never_save_pattern_wider_than_the_namespace_is_refused_over_mcp(scope: str) -> None:
    """Fails when MCP runs `blacklist.add` for a whole org or deployment, when the refusal
    does not name where an administrator adds the pattern, or when the namespace's own
    pattern, its sweep included, is refused too."""
    op = OPERATIONS_BY_NAME["blacklist.add"]
    wide = op.input_model(org=ORG, namespace=NS, pattern="card number", scope=scope, sweep=True)

    refused = asyncio.run(mcp_call._person_field_refusal(1, op, wide, {}, "req-1"))

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["scope"])
    assert "Settings → Memory → Never save" in shown["instead"]
    assert "`loom guardrails never-save add" in shown["instead"]
    own = op.input_model(org=ORG, namespace=NS, pattern="card number", sweep=True)
    assert asyncio.run(mcp_call._person_field_refusal(1, op, own, {}, "req-1")) is None


@pytest.mark.parametrize("loom_op", [False, True])
@pytest.mark.parametrize("scope", ["org", "global"])
def test_a_wider_never_save_pattern_reaches_no_handler_by_tool_name_or_loom_op(
    monkeypatch: pytest.MonkeyPatch, loom_op: bool, scope: str
) -> None:
    """Fails when a `blacklist.add` for a whole org or deployment reaches its handler over
    MCP, by its tool name or through `loom_op`, or when the namespace's own pattern stops
    reaching it."""
    wide = {"pattern": "card number", "scope": scope}

    result, reached = _source_call(monkeypatch, "blacklist.add", wide, loom_op=loom_op)

    assert reached == []
    shown = result["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["scope"])
    own = {"pattern": "card number"}
    _, reached = _source_call(monkeypatch, "blacklist.add", own, loom_op=loom_op)
    assert [r.scope for r in reached] == ["namespace"]


def test_mcp_offers_no_scope_for_a_never_save_pattern() -> None:
    """Fails when the listed `loom_blacklist_add`, the `loom_op` help row or the argument
    feedback of `blacklist.add` names `scope`: the namespace's pattern, the default, is the
    one MCP serves."""
    op = OPERATIONS_BY_NAME["blacklist.add"]
    listed = {t["name"]: t for t in _listing("core", True)}

    shown = listed[op.mcp_tool_name]["inputSchema"]["properties"]

    row = next(r for r in mcp_op.catalog(op.name, limit=1000)["ops"] if r["op"] == op.name)
    assert "pattern" in shown and "scope" not in shown
    assert "scope" not in arg_feedback.optional_args(op)
    assert "scope" not in row["optional"]


def test_a_recording_config_that_states_the_notice_is_refused_over_mcp() -> None:
    """Fails when an agent can store the statement that participants were told inside a
    config, or when a config without it is held back as a person's field."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    people = {"provider": "zoom", "scope": "users", "users": ["ana@example.com"]}
    stated = op.input_model(
        org=ORG, namespace=NS, name="calls", config=people | {"participants_notified": True}
    )

    refused = asyncio.run(mcp_call._person_field_refusal(1, op, stated, {}, "req-1"))

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["participants_notified"])
    assert "--participants-notified" in shown["instead"]
    unstated = op.input_model(org=ORG, namespace=NS, name="calls", config=people)
    assert asyncio.run(mcp_call._person_field_refusal(1, op, unstated, {}, "req-1")) is None


_PERSON_SCOPE = json.dumps(
    {
        "preview_id": "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10",
        "namespaces": [NS],
        "identifiers": {"emails": ["ana@example.com"]},
    }
)


def test_a_person_export_is_refused_over_mcp_and_names_where_a_person_exports() -> None:
    """Fails when an agent's export of a person's words and items reaches the handler, or
    the refusal reads as a refusal of the whole op: its text says only the speaker scope is
    refused, names the dashboard tab and the command, and the scopes MCP still serves."""
    op = OPERATIONS_BY_NAME["erasure.export"]
    given = op.input_model(
        org=ORG, scope_type="speaker", scope_value=_PERSON_SCOPE, requester="ops@example.com"
    )

    refused = asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1"))

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["scope_type"])
    instead = shown["instead"]
    assert instead.startswith("Only the speaker scope is refused here")
    assert "Erasures tab of Holds and erasures" in instead
    assert "`loom erasure speaker export --preview-file <file>`" in instead
    assert "user_id, namespace and namespace_list scopes stay callable through loom_op" in instead


@pytest.mark.parametrize(
    ("scope_type", "scope_value"),
    [("user_id", "u-42"), ("namespace", NS), ("namespace_list", json.dumps([NS, "ops"]))],
)
def test_every_other_export_scope_stays_callable_over_mcp(
    scope_type: str, scope_value: str
) -> None:
    op = OPERATIONS_BY_NAME["erasure.export"]
    given = op.input_model(
        org=ORG, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    assert asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1")) is None


DIGEST = "ab" * 32


def _assign(**changed: Any) -> Any:
    """A worker assignment of the source `wiki`, its fields as `changed` sets them."""
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "wiki",
        "worker_subject": "sa:fleet:scout",
        "reader": "http_mapped",
        "ref": "pages-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}],
        **changed,
    }
    return OPERATIONS_BY_NAME["knowledge.source.worker_assign"].input_model(**body)


def _held(digest: str = DIGEST, reader: str = "http_mapped") -> KnowledgeSource:
    """The registry row of `wiki`, assigned the profile `digest` on `reader`."""
    return encode_assigned_source(
        org=ORG,
        namespace=NS,
        name="wiki",
        source_id="11111111-2222-4333-8444-555555555555",
        worker_subject="sa:fleet:scout",
        registrant="sa:host",
        access=NAMESPACE_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader=reader,
            ref="pages-1",
            generation=1,
            profile_digest=digest,
            selection="selected",
            changed_since=False,
            max_documents=2000,
            paused=False,
        ),
        items=(AssignedItem(id="page-1"),),
    )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source `get_source` answers, under "row": None for no source; an exception
    is raised. Each read's (org, namespace, name) is kept under "reads", and whether it
    read sequentially as a decision statement under "scopes"."""
    state: dict[str, Any] = {"row": None, "reads": [], "scopes": []}

    async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        state["reads"].append((org, namespace, name))
        state["scopes"].append((ch.sequential_reads_active(), ch.decision_reads_var.get()))
        if isinstance(state["row"], Exception):
            raise state["row"]
        return state["row"]

    monkeypatch.setattr(assigned.store, "get_source", get_source)
    return state


def _refusal(given: Any) -> dict[str, Any] | None:
    op = OPERATIONS_BY_NAME["knowledge.source.worker_assign"]
    refused = asyncio.run(mcp_call._person_field_refusal(1, op, given, {}, "req-1"))
    return None if refused is None else refused["result"]["structuredContent"]


@pytest.mark.parametrize(
    "row",
    [None, "other_digest", OSError("the registry did not answer")],
    ids=["unknown_name", "another_digest", "unread"],
)
def test_binding_a_worker_profile_is_refused_over_mcp(registry: dict[str, Any], row: Any) -> None:
    """Fails when a call that binds a source to a digest it is not assigned, creates an
    assignment, or comes while the registry cannot be read is served over MCP, or the
    refusal does not name the command a person runs and the dashboard form that creates
    an assignment, or that text is the one any other op's `profile_digest` would get."""
    registry["row"] = _held("cd" * 32) if row == "other_digest" else row
    shown = _refusal(_assign())
    assert shown is not None and shown["code"] == "OP_NOT_ON_MCP"
    assert shown["fields"] == ["profile_digest"]
    assert "loom knowledge source assign" in shown["instead"]
    assert "--profile-digest" in shown["instead"]
    assert "Add a source" in shown["instead"]
    assert registry["reads"] == [(ORG, NS, "wiki")]
    # The text says what to do on this op alone: another op that takes a digest names
    # none of it.
    assert mcp_op.person_field_instead("knowledge.source.sync_now", "profile_digest") is None


def test_an_assignment_that_keeps_its_digest_is_served_over_mcp(
    registry: dict[str, Any],
) -> None:
    """Fails when the registration is read on a replica that may not have seen a
    person's rebinding, or as a statement that may answer from the condition cache."""
    registry["row"] = _held()
    assert _refusal(_assign(items=[{"id": "page-2"}], paused=True)) is None
    assert registry["scopes"] == [(True, True)]


def test_declaring_that_an_upstream_restricts_no_item_is_refused_over_mcp(
    registry: dict[str, Any],
) -> None:
    """Fails when an assignment that first declares `upstream_rights` `none`, which lets
    every reader of the namespace read the source with no acknowledgement, is served over
    MCP, or the refusal names no place a person declares it, or that text is the one any
    other op's `upstream_rights` would get; `per_item`, which only restricts, a re-sent
    `none` the source already holds, and a `none` sent for a mapped spec, which declares
    nothing and needs the acknowledgement, stay served."""
    registry["row"] = _held(reader="table")
    shown = _refusal(_assign(reader="table", upstream_rights="none"))
    assert shown is not None and shown["code"] == "OP_NOT_ON_MCP"
    assert shown["fields"] == ["upstream_rights"]
    assert "Edit assignment" in shown["instead"] and "upstream_rights=none" in shown["instead"]
    assert mcp_op.person_field_instead("knowledge.source.update", "upstream_rights") is None
    assert _refusal(_assign(reader="table", upstream_rights="per_item")) is None
    registry["row"] = replace(
        _held(reader="table"), upstream_rights={"value": "none", "at": "2026-01-01"}
    )
    assert _refusal(_assign(reader="table", upstream_rights="none")) is None
    registry["row"] = _held()
    assert _refusal(_assign(upstream_rights="none")) is None
    registry["row"] = OSError("the registry did not answer")
    shown = _refusal(_assign(reader="table", upstream_rights="none"))
    assert shown is not None and shown["fields"] == ["profile_digest", "upstream_rights"]


def test_a_caller_the_role_gate_refuses_is_told_that_first(
    registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the registry is read for a caller the gate refuses, so a caller without
    the role learns whether a source is assigned a digest."""
    monkeypatch.setattr(mcp_call.gates, "authorize", AsyncMock(side_effect=PermissionError("no")))
    role_refusal = {"isError": True, "structuredContent": {"code": "AUTH_INSUFFICIENT"}}
    monkeypatch.setattr(mcp_call, "forbidden_result", AsyncMock(return_value=role_refusal))
    monkeypatch.setattr(mcp_call, "_emit_refused", lambda *_a, **_k: True)
    op = OPERATIONS_BY_NAME["knowledge.source.worker_assign"]
    viewer = principal("viewer", org=ORG, namespaces=(NS,))
    answer = asyncio.run(mcp_call._authorize_call(7, op, _assign(), {}, viewer, "req-1"))
    assert isinstance(answer, dict)
    assert answer["result"]["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert registry["reads"] == []
