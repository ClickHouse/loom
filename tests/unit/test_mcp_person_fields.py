"""The fields only a person gives, over MCP: a call that sends one is refused with
OP_NOT_ON_MCP before its handler runs, naming the first such field, and the refusal names
where a person gives it, a command naming its namespace and source in full. A never-save
pattern for a whole org or deployment is one: MCP serves the namespace's. An export of
a person's words and items is refused, and the export's other scopes are served."""

from __future__ import annotations

import json

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_feedback, mcp_call, mcp_op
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

    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")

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

    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")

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

    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"][0]) == ("OP_NOT_ON_MCP", "tier_override_reason")
    assert "--tier-override-reason" in shown["instead"]
    alone = op.input_model(org=ORG, namespace=NS, name="drive", tier="staging")
    assert mcp_call._person_field_refusal(1, op, alone, {}, "req-1") is None


@pytest.mark.parametrize("field", sorted(mcp_op._PERSON_FIELD_INSTEAD))
def test_every_source_command_a_refusal_names_takes_the_namespace_and_the_source(
    field: str,
) -> None:
    """A command without `--namespace` acts on the default namespace's source of that name,
    or none: the person runs what the text says."""
    instead = mcp_op._PERSON_FIELD_INSTEAD[field]
    if "loom knowledge source" in instead:
        assert "--namespace <ns>" in instead and "--name <source>" in instead, field


@pytest.mark.parametrize("scope", ["org", "global"])
def test_a_never_save_pattern_wider_than_the_namespace_is_refused_over_mcp(scope: str) -> None:
    """Fails when MCP runs `blacklist.add` for a whole org or deployment, when the refusal
    does not name where an administrator adds the pattern, or when the namespace's own
    pattern, its sweep included, is refused too."""
    op = OPERATIONS_BY_NAME["blacklist.add"]
    wide = op.input_model(org=ORG, namespace=NS, pattern="card number", scope=scope, sweep=True)

    refused = mcp_call._person_field_refusal(1, op, wide, {}, "req-1")

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["scope"])
    assert "Settings → Memory → Never save" in shown["instead"]
    assert "`loom guardrails never-save add" in shown["instead"]
    own = op.input_model(org=ORG, namespace=NS, pattern="card number", sweep=True)
    assert mcp_call._person_field_refusal(1, op, own, {}, "req-1") is None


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

    refused = mcp_call._person_field_refusal(1, op, stated, {}, "req-1")

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["participants_notified"])
    assert "--participants-notified" in shown["instead"]
    unstated = op.input_model(org=ORG, namespace=NS, name="calls", config=people)
    assert mcp_call._person_field_refusal(1, op, unstated, {}, "req-1") is None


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

    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")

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
    assert mcp_call._person_field_refusal(1, op, given, {}, "req-1") is None
