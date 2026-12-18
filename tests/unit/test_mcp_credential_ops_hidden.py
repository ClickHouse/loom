"""Every request field that carries an upstream credential is marked `CREDENTIAL`, and no
op whose input holds a marked field is served over MCP. A field whose wire name reads as a
credential (the rule that masks one in an example, `server.observability.audit.is_credential`
over the name's words, on a type that is no Literal or Enum) is marked or reviewed below."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any, Literal, get_args

import pytest
from pydantic import BaseModel, Field, create_model
from pydantic.fields import FieldInfo

from server.knowledge.api.models_sources import (
    KnowledgeSourceRotateInput,
    KnowledgeSourceRotateOutput,
)
from server.observability.audit import is_vocabulary
from server.operations.base import CREDENTIAL, Operation
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import CREDENTIAL_INPUT_OPS, MCP_ASSISTANT_OPS, hidden_from_mcp
from server.transport.arg_feedback import _marks_credential
from tests.unit.nesting_transports import probe

# Reviewed names that read as a credential and carry none, with why.
_NOT_AN_UPSTREAM_CREDENTIAL: dict[tuple[str, str], str] = {
    ("grants.accept_invite", "secret"): (
        "a Loom invite code the invited person pastes; it opens one invite and reaches no "
        "upstream service"
    ),
}


def _models_in(annotation: Any) -> Iterator[type[BaseModel]]:
    """The models `annotation` holds: itself, or inside a list, tuple, dict value, Optional
    or union, at any depth."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
        return
    for arg in get_args(annotation):
        yield from _models_in(arg)


def _fields(
    model: type[BaseModel], prefix: str = "", above: frozenset[type[BaseModel]] = frozenset()
) -> Iterator[tuple[str, FieldInfo]]:
    """(dotted wire path, field) for every field of `model` and of each nested model it
    holds; a model already on the path is not walked again."""
    above = above | {model}
    for name, info in model.model_fields.items():
        path = f"{prefix}{info.alias or name}"
        yield path, info
        for sub in _models_in(info.annotation):
            if sub not in above:
                yield from _fields(sub, f"{path}.", above)


def _marked(info: FieldInfo) -> bool:
    extra = info.json_schema_extra
    return isinstance(extra, dict) and extra.get("x-loom-credential") is True


def _reads_as_credential(path: str, info: FieldInfo) -> bool:
    return _marks_credential(path.rsplit(".", 1)[-1]) and not is_vocabulary(info.annotation)


def _on_mcp(op: Operation) -> bool:
    """Whether some MCP connection can reach `op`: any deployment's listing or `loom_op`,
    the compiler-tier upload switch on, or the assistant toolset, which serves its own
    reads whether hidden or not."""
    return not hidden_from_mcp(op.name, code_upload_tools=True) or op.name in MCP_ASSISTANT_OPS


def offenders(ops: Iterable[Operation]) -> list[str]:
    """ "op: path" for each marked field of an op MCP can reach."""
    return [
        f"{op.name}: {path}"
        for op in ops
        if _on_mcp(op)
        for path, info in _fields(op.input_model)
        if _marked(info)
    ]


def unreviewed(ops: Iterable[Operation]) -> list[str]:
    """ "op: path" for each field that reads as a credential, is not marked and is not in
    the reviewed table."""
    return [
        f"{op.name}: {path}"
        for op in ops
        for path, info in _fields(op.input_model)
        if _reads_as_credential(path, info)
        and not _marked(info)
        and (op.name, path) not in _NOT_AN_UPSTREAM_CREDENTIAL
    ]


async def _never_run(_inp: Any) -> Any:
    raise AssertionError("the census runs no handler")


def test_no_op_whose_input_carries_a_credential_is_served_over_mcp() -> None:
    """Fails when MCP can reach an op whose input has a field marked `CREDENTIAL`."""
    assert offenders(ALL_OPERATIONS) == [], (
        "add the op to CREDENTIAL_INPUT_OPS (server/operations/toolsets.py), with an _INSTEAD "
        "row naming where the user sets the credential"
    )


def test_every_field_named_as_a_credential_is_marked_or_reviewed() -> None:
    """Fails when an input field reads as a credential and neither carries `CREDENTIAL` nor
    has a row in the reviewed table."""
    assert unreviewed(ALL_OPERATIONS) == [], (
        "mark the field json_schema_extra=CREDENTIAL (server/operations/base.py), or add it "
        "to _NOT_AN_UPSTREAM_CREDENTIAL with why it carries no credential"
    )


def test_each_credential_op_carries_a_marked_field() -> None:
    """Fails when an op on the credential list no longer takes a credential."""
    for name in sorted(CREDENTIAL_INPUT_OPS):
        assert any(_marked(info) for _, info in _fields(OPERATIONS_BY_NAME[name].input_model))


@pytest.mark.parametrize(("op", "path"), sorted(_NOT_AN_UPSTREAM_CREDENTIAL))
def test_each_reviewed_field_exists_reads_as_a_credential_and_is_unmarked(
    op: str, path: str
) -> None:
    fields = dict(_fields(OPERATIONS_BY_NAME[op].input_model))
    assert path in fields
    assert _reads_as_credential(path, fields[path]) and not _marked(fields[path])


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("access_token", True),
        ("client_secret", True),
        ("password", True),
        ("signing_secret", True),
        ("signingSecret", True),
        ("credential", True),
        ("bot_token", True),
        ("api_key", True),
        ("webhook_secret_ref", False),
        ("token_budget", False),
        ("section_token_budgets", False),
        ("max_tokens", False),
    ],
)
def test_the_name_rule(name: str, expected: bool) -> None:
    assert _reads_as_credential(name, FieldInfo.from_annotation(str)) is expected


def test_a_literal_named_as_a_credential_reads_as_none() -> None:
    mode = FieldInfo.from_annotation(Literal["service", "connected"])
    assert not _reads_as_credential("credential_mode", mode)


def test_a_marked_field_on_a_listed_op_fails() -> None:
    key = create_model("ProbeKey", secret_key=(str, Field("", json_schema_extra=CREDENTIAL)))
    keys: Any = list[key]  # type: ignore[valid-type]
    model = create_model("ProbeListedInput", org=(str, ...), keys=(keys, []))
    op = probe("probe.credential_listed", model, KnowledgeSourceRotateOutput, _never_run)
    assert offenders([op]) == ["probe.credential_listed: keys.secret_key"]
    assert unreviewed([op]) == []


def test_an_unmarked_credential_name_fails() -> None:
    model = create_model("ProbeUnmarkedInput", org=(str, ...), bot_token=(str | None, None))
    op = probe("probe.credential_unmarked", model, KnowledgeSourceRotateOutput, _never_run)
    assert unreviewed([op]) == ["probe.credential_unmarked: bot_token"]
    assert offenders([op]) == []


def test_the_marker_is_schema_only() -> None:
    """The marker adds one key to the field's JSON schema and changes no validation."""
    prop = KnowledgeSourceRotateInput.model_json_schema()["properties"]["credential"]
    assert prop["x-loom-credential"] is True
    payload = {"org": "acme", "namespace": "team", "name": "eng", "credential": "k-1"}
    assert KnowledgeSourceRotateInput.model_validate(payload).credential == "k-1"
