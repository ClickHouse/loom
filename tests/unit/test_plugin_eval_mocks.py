"""The plugin eval's loom replies are valid answers of the tools they stand in
for.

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
- for `loom_op`: the tool is an agent mock
  (https://code.claude.com/docs/en/plugin-evals#mock-files), whose body is the
  instructions the judge model answers from. Each sample reply the body gives
  is held to the same rule as the op's own tool. `help` is the tool's own
  catalog and has its shape.

The body of `loom_op.md` has one format, which `_sections` reads: a section
per op, opened by a heading line that is `###` and the op's name in
backticks; every fenced `json` block of a section is a sample reply of that
op.

`{{input.<field>}}` placeholders in a fixed `<tool>.md`, which the eval
runner fills from the call, are validated as strings.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from bench.skill_eval import parse_frontmatter
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import mcp_op
from tests.unit.loom_op_marks import synthetic_descriptors

EVALS = Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/evals"
MOCKS = EVALS / "mocks/loom"
_OPS = {op.mcp_tool_name: op for op in ALL_OPERATIONS}
_SYNTHETIC = {d["name"]: d.get("outputSchema") or {} for d in synthetic_descriptors("core")}
_PLACEHOLDER = re.compile(r"\{\{\s*input\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}")
_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "object": dict,
    "string": str,
    "array": list,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
}
_FILES = sorted(MOCKS.glob("*.md"))
_LOOM_OP = MOCKS / f"{mcp_op.LOOM_OP_TOOL_NAME}.md"
_FIXED = [p for p in _FILES if p != _LOOM_OP]
# The format of the `loom_op` body: a heading per op, sample replies in `json` fences.
_SECTION = re.compile(r"^### `([^`\n]+)`[ \t]*$", re.MULTILINE)
_SAMPLE = re.compile(r"^```json\n(.*?)\n```[ \t]*$", re.MULTILINE | re.DOTALL)
_HELP = "help"
_WORKING_MEMORY_WRITES = ("working_memory.set", "working_memory.append")
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
# How a session names the plugin's `loom_op` tool.
_LOOM_OP_TOOL = f"mcp__plugin_loom_loom__{mcp_op.LOOM_OP_TOOL_NAME}"


def _body(path: Path) -> tuple[dict[str, str], str]:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    return meta, body.strip()


def _reply(path: Path) -> tuple[str, Any]:
    meta, body = _body(path)
    return meta.get("type", ""), json.loads(_PLACEHOLDER.sub("placeholder", body))


def _sections() -> dict[str, list[Any]]:
    """Op name → the sample replies of its section in the `loom_op` body."""
    parts = _SECTION.split(_body(_LOOM_OP)[1])
    names, texts = parts[1::2], parts[2::2]
    assert len(names) == len(set(names)), f"an op with two sections: {sorted(names)}"
    return {
        name: [json.loads(sample) for sample in _SAMPLE.findall(text)]
        for name, text in zip(names, texts, strict=True)
    }


_SECTIONS = _sections()
_SAMPLES = [
    pytest.param(name, sample, id=f"{name}-{i}")
    for name, samples in _SECTIONS.items()
    for i, sample in enumerate(samples)
]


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


def test_loom_op_is_answered_from_instructions_that_keep_the_session_state() -> None:
    """Fails when `loom_op` is a fixed reply, which cannot answer a read from the
    write before it: a session that reads its claim back gets an error or another
    block, and keeps the claim in memory rows instead. Fails too when the mock may
    end a run, which only the case does, and on a template in the body: the runner
    fills one in from a file or from the call, so a reply would live outside the
    sections these tests read."""
    meta, body = _body(_LOOM_OP)
    assert meta.get("type") == "agent"
    assert meta.get("abort_when", "").lower().startswith("never")
    assert "{{" not in body, "every reply is in the body, as written"
    assert _SECTIONS, "the body has no section for an op"


def test_no_fixture_file_is_left() -> None:
    """Fails on a reply kept as a file beside the instructions: nothing serves it,
    and it is a second copy of what the body says."""
    assert not (MOCKS / "fixtures").exists()


def test_each_section_is_for_an_op_and_gives_a_sample_reply() -> None:
    """Fails on a section named for no op, and on one with no sample: the judge
    model then invents the reply's fields."""
    unknown = sorted(set(_SECTIONS) - set(OPERATIONS_BY_NAME) - {_HELP})
    assert not unknown, f"sections for ops the registry does not have: {unknown}"
    empty = sorted(name for name, samples in _SECTIONS.items() if not samples)
    assert not empty, f"sections with no sample reply: {empty}"


@pytest.mark.parametrize(("name", "sample"), _SAMPLES)
def test_a_sample_reply_is_a_valid_answer_of_its_op(name: str, sample: Any) -> None:
    """Fails on a sample that drifted from the op's output model: a field the
    model does not have, a required field left out, a value of another type. The
    judge model answers with the sample's fields."""
    if name == _HELP:
        want = mcp_op.catalog("task.list", toolset="coding")
        assert set(sample) == set(want), "help: not the catalog's keys"
        rows = set(want["ops"][0]) | {"optional"}
        for row in sample["ops"]:
            assert row["op"] in OPERATIONS_BY_NAME, f"help: no op {row['op']!r}"
            assert set(row) <= rows, f"help: {row['op']} has keys a catalog row lacks"
        return
    _assert_instance(sample, OPERATIONS_BY_NAME[name].output_model, f"{name} sample")


def test_the_ops_the_graders_count_through_loom_op_have_a_section() -> None:
    """Fails when an op a grader counts has no section: the call answers an
    error where a plugin session reads the op's result."""
    counted: set[str] = set()
    for path in sorted(EVALS.rglob("graders/*.md")):
        found = _FRONT_MATTER.match(path.read_text(encoding="utf-8"))
        grader = yaml.safe_load(found.group(1)) if found else {}
        if grader.get("tool") != _LOOM_OP_TOOL or grader.get("min", 1) < 1:
            continue
        match = re.compile(grader["input_match"])
        counted |= {
            name for name in (_HELP, *OPERATIONS_BY_NAME) if match.search(json.dumps({"op": name}))
        }
    assert {_HELP, *_WORKING_MEMORY_WRITES} <= counted, "the graders no longer count these"
    missing = sorted(counted - set(_SECTIONS))
    assert not missing, f"ops a grader counts that the body does not answer: {missing}"


def test_each_op_the_help_reply_lists_has_a_section() -> None:
    """Fails when the catalog names an op the body does not answer: the model
    calls the op the catalog gave it, reads an error where a plugin session reads
    the op's result, and tries another op."""
    (catalog,) = _SECTIONS[_HELP]
    listed = {row["op"] for row in catalog["ops"]}
    assert listed, "the help reply lists no op"
    missing = sorted(listed - set(_SECTIONS))
    assert not missing, f"ops the help reply lists that the body does not answer: {missing}"


def test_a_working_memory_read_answers_a_written_block_and_a_missing_one() -> None:
    """Fails when the read has one sample only: the judge model then answers
    `found: false` after a set, which reads as a lost write, or a block nobody
    wrote."""
    samples = _SECTIONS["working_memory.get"]
    assert sorted(sample["found"] for sample in samples) == [False, True]
    for sample in samples:
        length = len(sample["content"])
        assert (length > 0) == sample["found"]
        assert sample["fill_ratio"] == round(length / sample["char_limit"], 3)


@pytest.mark.parametrize("name", _WORKING_MEMORY_WRITES)
def test_a_working_memory_write_sample_states_a_stored_length(name: str) -> None:
    """Fails on a `value_length` of 0, which reads as nothing stored, and on a
    `fill_ratio` the op would not compute from the sample's own numbers."""
    for sample in _SECTIONS[name]:
        assert 0 < sample["value_length"] <= sample["char_limit"]
        assert sample["fill_ratio"] == round(sample["value_length"] / sample["char_limit"], 3)


def test_no_reply_carries_an_id_or_a_hash_of_zeros() -> None:
    """Fails on an id or a hash that is a run of zeros in the reply to a write:
    the model reads it as a write the server did not keep."""
    replies = {path.name: _reply(path)[1] for path in _FIXED}
    replies |= {
        f"{name} sample {i}": sample
        for name, samples in _SECTIONS.items()
        for i, sample in enumerate(samples)
    }
    assert (
        replies["loom_memory_set.md"]["memory_id"] and replies["memory.pin sample 0"]["memory_id"]
    )
    zeros = sorted(
        f"{name}: {key}"
        for name, reply in replies.items()
        for key in ("memory_id", "doc_id", "content_sha256", "schema_id", "record_id")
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
