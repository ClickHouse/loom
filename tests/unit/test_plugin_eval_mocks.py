"""The plugin eval's fixed loom replies are valid answers of the tools they
stand in for.

`integrations/claude-code-plugin/evals/mocks/loom/<tool>.md` answers the
eval agent in place of the loom MCP server. A mock that drifts from the wire
contract (a renamed field, a field the output model no longer has) grades
the skill against a server that does not exist. Each reply must therefore
be:

- for a registry op: a valid instance of the op's output model, with no key
  outside the model;
- for a synthetic tool (`loom_search`): an object matching the `outputSchema`
  its MCP descriptor declares: required keys present, declared types, no
  undeclared key;
- for `loom_op`: the content of `fixtures/<op>.json`, the file named for the
  op of the call, held to the same rule as that op's own tool. `help` is the
  tool's own catalog and has its shape.

`{{input.<field>}}` placeholders in a `<tool>.md`, which the eval runner
fills from the call, are validated as strings. A fixture is served as
written, so it holds none.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from bench.skill_eval import parse_frontmatter
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import mcp_op
from tests.unit.loom_op_marks import synthetic_descriptors

MOCKS = Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/evals/mocks/loom"
_OPS = {op.mcp_tool_name: op for op in ALL_OPERATIONS}
_SYNTHETIC = {d["name"]: d.get("outputSchema") or {} for d in synthetic_descriptors("core")}
_PLACEHOLDER = re.compile(r"\{\{\s*input\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}")
# The body that answers a call with the file named for its `op`
# (https://code.claude.com/docs/en/plugin-evals#mock-mcp-servers).
_FIXTURE_INCLUDE = "{{file:fixtures/{input.op}.json}}"
_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "object": dict,
    "string": str,
    "array": list,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
}
_FILES = sorted(MOCKS.glob("*.md"))
_FIXED = [p for p in _FILES if p.stem != mcp_op.LOOM_OP_TOOL_NAME]
_FIXTURES = sorted((MOCKS / "fixtures").glob("*.json"))
_WORKING_MEMORY_WRITES = ("working_memory.set", "working_memory.append")


def _body(path: Path) -> tuple[str, str]:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    return meta.get("type", ""), body.strip()


def _reply(path: Path) -> tuple[str, Any]:
    kind, body = _body(path)
    return kind, json.loads(_PLACEHOLDER.sub("placeholder", body))


def _fixture(name: str) -> Any:
    return json.loads((MOCKS / "fixtures" / f"{name}.json").read_text(encoding="utf-8"))


def _model_keys(model: type[BaseModel]) -> set[str]:
    return {f.alias or name for name, f in model.model_fields.items()} | set(model.model_fields)


def _assert_instance(reply: Any, model: type[BaseModel], source: str) -> None:
    try:
        model.model_validate(reply)
    except ValidationError as e:
        pytest.fail(f"{source} is not a {model.__name__}: {e}")
    extra = sorted(set(reply) - _model_keys(model))
    assert not extra, f"{source}: keys {model.__name__} does not have: {extra}"


def _schema_problems(value: Any, schema: dict[str, Any]) -> list[str]:
    want = schema.get("type")
    if want and not isinstance(value, _JSON_TYPES[want]):
        return [f"expected {want}, got {type(value).__name__}"]
    if not isinstance(value, dict):
        return []
    props = schema.get("properties") or {}
    out = [f"missing required {k!r}" for k in schema.get("required", []) if k not in value]
    out += [f"undeclared key {k!r}" for k in value if props and k not in props]
    for k, sub in props.items():
        if k in value:
            out += [f"{k}: {p}" for p in _schema_problems(value[k], sub)]
    return out


def test_there_are_mocks_and_each_names_a_tool() -> None:
    assert _FILES, f"no mocks under {MOCKS}"
    unknown = [p.stem for p in _FILES if p.stem not in _OPS and p.stem not in _SYNTHETIC]
    assert not unknown, f"mocks for tools the server does not expose: {unknown}"


@pytest.mark.parametrize("path", _FIXED, ids=[p.stem for p in _FIXED])
def test_a_fixed_reply_is_a_valid_answer_of_its_tool(path: Path) -> None:
    kind, reply = _reply(path)
    assert kind == "fixed", f"{path.name}: only fixed replies are validated, got {kind!r}"
    op = _OPS.get(path.stem)
    if op is None:
        problems = _schema_problems(reply, _SYNTHETIC[path.stem])
        assert not problems, f"{path.name} vs {path.stem} outputSchema: {problems}"
        return
    _assert_instance(reply, op.output_model, path.name)


def test_loom_op_answers_with_the_fixture_named_for_the_op() -> None:
    """Fails when `loom_op` answers every op with one reply: a write routed
    through it then reads as a catalog, and the model takes it for a failure."""
    kind, body = _body(MOCKS / f"{mcp_op.LOOM_OP_TOOL_NAME}.md")
    assert kind == "fixed"
    assert body == _FIXTURE_INCLUDE
    assert _FIXTURES, f"no fixtures under {MOCKS / 'fixtures'}"


@pytest.mark.parametrize("path", _FIXTURES, ids=[p.stem for p in _FIXTURES])
def test_a_fixture_is_a_valid_answer_of_the_op_it_is_named_for(path: Path) -> None:
    """Fails on a fixture named for no op, one that drifted from the op's output
    model, and one that holds a template: the file is served as written, so the
    model would read the braces."""
    text = path.read_text(encoding="utf-8")
    assert "{{" not in text, f"{path.name}: a fixture is served as written"
    reply = json.loads(text)
    if path.stem == "help":
        want = mcp_op.catalog("task.list", toolset="coding")
        assert set(reply) == set(want), f"{path.name}: not the catalog's keys"
        rows = set(want["ops"][0]) | {"optional"}
        for row in reply["ops"]:
            assert row["op"] in OPERATIONS_BY_NAME, f"{path.name}: no op {row['op']!r}"
            assert set(row) <= rows, f"{path.name}: {row['op']} has keys a catalog row lacks"
        return
    op = OPERATIONS_BY_NAME.get(path.stem)
    assert op is not None, f"{path.name}: no registered op named {path.stem!r}"
    _assert_instance(reply, op.output_model, path.name)


def test_the_ops_the_graders_count_through_loom_op_have_a_fixture() -> None:
    """Fails when an op a grader counts has no fixture: the call answers an
    error where a plugin session reads the op's result."""
    served = {path.stem for path in _FIXTURES}
    assert {"help", *_WORKING_MEMORY_WRITES} <= served


def test_each_op_the_help_reply_lists_has_a_fixture() -> None:
    """Fails when the catalog names an op with no fixture: the model calls the op
    the catalog gave it, reads an error where a plugin session reads the op's
    result, and tries another op."""
    listed = {row["op"] for row in _fixture("help")["ops"]}
    assert listed, "the help reply lists no op"
    missing = sorted(listed - {path.stem for path in _FIXTURES})
    assert not missing, f"ops the help reply lists that answer no such fixture: {missing}"


def test_a_working_memory_read_has_no_fixture() -> None:
    """Fails when a read of working memory gets a fixed reply: it cannot hold
    what the call before it wrote, and `found: false` after a set reads as a
    lost write."""
    assert not (MOCKS / "fixtures" / "working_memory.get.json").exists()


@pytest.mark.parametrize("name", _WORKING_MEMORY_WRITES)
def test_a_working_memory_reply_names_the_default_block_and_a_stored_length(name: str) -> None:
    """Fails on a `value_length` of 0, which reads as nothing stored, and on a
    block other than the op's default: a fixture cannot echo the caller's
    `block_key`, and the README says which block the reply names."""
    reply = _fixture(name)
    default = OPERATIONS_BY_NAME[name].input_model.model_fields["block_key"].default
    assert reply["block_key"] == default
    assert 0 < reply["value_length"] <= reply["char_limit"]
    assert reply["fill_ratio"] == round(reply["value_length"] / reply["char_limit"], 3)


def test_no_reply_carries_an_id_or_a_hash_of_zeros() -> None:
    """Fails on an id or a hash that is a run of zeros in the reply to a write:
    the model reads it as a write the server did not keep."""
    replies = {path.name: _reply(path)[1] for path in _FIXED}
    replies |= {path.name: json.loads(path.read_text(encoding="utf-8")) for path in _FIXTURES}
    assert replies["loom_memory_set.md"]["memory_id"] and replies["memory.pin.json"]["memory_id"]
    zeros = sorted(
        f"{name}: {key}"
        for name, reply in replies.items()
        for key in ("memory_id", "doc_id", "content_sha256")
        if "00000000" in str(reply.get(key, ""))
    )
    assert not zeros, f"replies that read as placeholders: {zeros}"


def test_the_schema_check_refuses_an_undeclared_or_mistyped_key() -> None:
    schema = _SYNTHETIC["loom_activate"]
    assert _schema_problems({"primer": "p"}, schema) == []
    assert _schema_problems({}, schema) == ["missing required 'primer'"]
    assert _schema_problems({"primer": 1, "x": 0}, schema) == [
        "undeclared key 'x'",
        "primer: expected string, got int",
    ]
