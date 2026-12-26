"""docs/guides/migrate-agent-framework.md against the code. Its closing table names the ops,
settings, SDK names, commands and fields the guide uses: each op is registered and listed
where the table says, each setting is in the settings catalog, each SDK name resolves on an
Agent built without a server or is an option of its constructor, each command parses, and
each field is in its op's input or answer. Every dotted name, setting and command the prose
names is a row, each step ends with the surface it uses, the prose names no product, and
the code of steps 11 and 12 and of the worked example is the example file's. Step 12's
table of answers classes each answer of a write once: its stored rows are the reasons
`memory.set` answers `withheld` with, its 422 rows every reason a write's label is refused
for, and each refused reason is one the server raises.
docs/guides/headless-bots.md gives each credential the writer rule `writer_of` computes
from the claims this test states for that credential's token; no token is minted. Pure: no
server, no network."""

from __future__ import annotations

import functools
import inspect
import itertools
import re
import shlex
import textwrap
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, get_args

import loom
import pytest

from server.cli.login import runs_sdk_command
from server.memory.domain.labels import Claims, writer_of
from server.memory.domain.memory_import import LABEL_REFUSALS
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import SYNTHETIC_TOOL_OPS, hidden_from_mcp
from server.settings import Settings
from server.transport.mcp_tools import listed_tool_names
from tests.unit._docs_tables import cells, section, table
from tests.unit._docs_tables import code_spans as spans_in
from tests.unit._migration_example import EXAMPLE
from tests.unit.cli_commands import console_faults
from tests.unit.markdown_links import FENCE, HEADING, links

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs/guides/migrate-agent-framework.md"
HEADLESS = ROOT / "docs/guides/headless-bots.md"
TS_SDK = ROOT / "sdk/typescript/src"
# Where the TypeScript Agent takes a constructor option: its own options, or its client's.
TS_OPTIONS = ("AgentOptions", "TransportOptions")
TABLE = "## Ops and settings this guide names"
CLOSING = ("## What stays with the framework", "## Worked example", TABLE, "## Related")
STEPS = range(1, 13)
SURFACE = "**Surface:**"
Kind = Literal["op", "setting", "SDK", "command", "field"]
# The MCP listing an op's `Where` names: the context tools beside the memory loop.
LISTING = "core+context"
# A `Where` of each kind that is no op: the SDKs that have the name, the command line.
SDKS = frozenset({"Python", "Python and TypeScript"})
COMMAND_LINES = frozenset({"SDK CLI", "server CLI"})
NOWHERE = "—"
# Dashboard pages a surface paragraph may name instead of a row.
PAGES = frozenset({"Library → Sources", "Settings → Tokens"})
DOTTED = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+")
FILE_SUFFIXES = frozenset({"json", "jsonl", "md", "py", "csv", "yaml", "toml", "txt", "pem", "sh"})
# The capitalised words the prose may use mid-sentence: Loom, public standards, the SDK
# languages and the dashboard's page words. A word joins only as a Loom kind or a public
# standard.
ALLOWED_PROPER = frozenset(
    {
        "Loom",
        "MCP",
        "HTTP",
        "JSON",
        "JSONL",
        "SQL",
        "OAuth",
        "OpenTelemetry",
        "UTF-8",
        "UTC",
        "CLI",
        "SDK",
        "API",
        "Python",
        "TypeScript",
        "Settings",
        "Tokens",
        "Library",
        "Sources",
        "Standard",
        "My",
    }
)
HEADLESS_TABLE = "### Which writer rule a credential follows"
# Step 12's table of answers: a write refused as sent, refused for now, and stored.
ANSWERS: Final = "### Refusals and kept writes"
ANSWER_COLUMNS: Final = ["Answer", "Reasons", "What it means", "What to do"]
REFUSED: Final = 422
STORED: Final = 200
ANSWER_STATUSES: Final = frozenset({REFUSED, 503, STORED})
PERSON = "ana@example.com"
# What the writer rule reads of the token each credential issues, as stated here, not read
# from a minted token: a service account's flag, the person who made it and whether it
# reads as them, a registered bot's flags, and the person behind a sign-in or a person's
# own root token.
CREDENTIALS: Mapping[str, Claims] = {
    "`loom init --agent`": Claims("sa:ci-reviewer-a1b2c3", is_service_account=True),
    "plugin self-signup": Claims("sa:laptop-a1b2c3", is_service_account=True),
    "`loom mint-token`": Claims("sa:ci-reviewer", is_service_account=True),
    "`loom mint-token --user-token`": Claims(PERSON, person=PERSON),
    "Settings → Tokens, Standard token": Claims(
        "sa:ci-d4e5f6", is_service_account=True, creator=PERSON
    ),
    "Settings → Tokens, My coding agent": Claims(
        "sa:laptop-d4e5f6", is_service_account=True, creator=PERSON, reads_as_creator=True
    ),
    "`loom token create`": Claims("sa:ci-d4e5f6", is_service_account=True, creator=PERSON),
    "`loom token create --personal`": Claims(
        "sa:laptop-d4e5f6", is_service_account=True, creator=PERSON, reads_as_creator=True
    ),
    "`loom bot create`": Claims("sa:nightly-triage", is_service_account=True, bot_flagged=True),
    "sign-in and OAuth": Claims(PERSON, person=PERSON),
}

_NUMBERED = re.compile(r"^## (\d+)\. .+$", re.MULTILINE)
_CALL = re.compile(r"\(.*\)$")
_LINK = re.compile(r"(?<!!)\[([^\]]*)\]\([^)\s]+\)")
_ITEM = re.compile(r"^(?:[-*]|\d+\.)\s+")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_SENTENCE_END = re.compile(r"[.!?][\"')]*\s+")
_STATUS = re.compile(r"\d+")
# A span that sets a field, such as `order: "recent"`.
_SETS = re.compile(r"([a-z][a-z0-9_]*): ")


@dataclass(frozen=True, slots=True)
class Row:
    name: str
    kind: Kind
    where: str
    steps: tuple[int, ...]


def _unquoted(cell: str) -> str:
    return cell.removeprefix("`").removesuffix("`")


def rows(text: str) -> list[Row]:
    """The rows of the closing table. ValueError on a name that is not one code span, a
    kind outside `Kind` or a step outside 1 to 12."""
    body = text.split(f"\n{TABLE}\n", 1)[1].split("\n## ", 1)[0]
    head, _, *lines = (cells(line) for line in body.splitlines() if line.startswith("|"))
    if head != ["Name", "Kind", "Where", "Steps"]:
        raise ValueError(f"the table's header is {head}")
    out: list[Row] = []
    for name, kind, where, steps in lines:
        if spans_in(name) != [_unquoted(name)]:
            raise ValueError(f"{name}: a name is one code span")
        if kind not in get_args(Kind):
            raise ValueError(f"{name}: kind {kind!r}")
        numbers = tuple(int(step) for step in steps.split(", "))
        if not set(numbers) <= set(STEPS):
            raise ValueError(f"{name}: steps {steps!r}")
        out.append(Row(_unquoted(name), kind, _unquoted(where), numbers))
    return out


@dataclass(frozen=True, slots=True)
class AnswerRow:
    # The Answer cell's leading number.
    status: int
    # The Reasons cell's code spans.
    reasons: tuple[str, ...]


def answer_rows(text: str) -> list[AnswerRow]:
    """The rows of the table under `ANSWERS` in step 12 of `text`. ValueError when the
    heading is missing from step 12, on a header other than `ANSWER_COLUMNS`, on a status
    outside `ANSWER_STATUSES` and on a Reasons cell with no code span."""
    _, found, body = sections(text).get(12, "").partition(f"\n{ANSWERS}\n")
    if not found:
        raise ValueError(f"step 12 has no {ANSWERS!r}")
    table_lines = itertools.takewhile(
        lambda line: line.startswith("|"),
        itertools.dropwhile(lambda line: not line.startswith("|"), body.splitlines()),
    )
    head, _, *lines = (cells(line) for line in table_lines)
    if head != ANSWER_COLUMNS:
        raise ValueError(f"the table of answers' header is {head}")
    out: list[AnswerRow] = []
    for answer, reasons, *_ in lines:
        status = _STATUS.match(answer)
        if status is None or int(status.group()) not in ANSWER_STATUSES:
            raise ValueError(f"{answer!r}: no status of {sorted(ANSWER_STATUSES)}")
        if not (spans := tuple(spans_in(reasons))):
            raise ValueError(f"{answer!r}: no reason")
        out.append(AnswerRow(int(status.group()), spans))
    return out


def prose(text: str) -> str:
    """The text with its fenced blocks removed."""
    return FENCE.sub("", text)


def code_spans(text: str) -> list[str]:
    """The inline code spans of the prose."""
    return spans_in(prose(text))


def sections(text: str) -> dict[int, str]:
    """The body of each `## <n>. <title>` section, by its number."""
    out: dict[int, str] = {}
    for head in _NUMBERED.finditer(text):
        end = text.find("\n## ", head.end())
        out[int(head.group(1))] = text[head.end() : end if end != -1 else None]
    return out


def dotted(span: str) -> str | None:
    """The span less a trailing call, when that is a dotted name and not a file name."""
    name = _CALL.sub("", span)
    if DOTTED.fullmatch(name) and name.rsplit(".", 1)[1] not in FILE_SUFFIXES:
        return name
    return None


def command(span: str) -> str | None:
    """The command a `loom` span runs: its words before the first flag or placeholder."""
    if not span.startswith("loom "):
        return None
    return " ".join(itertools.takewhile(lambda w: not w.startswith(("-", "<")), span.split()))


def stands_for(span: str) -> str | None:
    """The name a span stands for beside itself: the dotted name it calls, the command it
    runs, or the field it sets."""
    if found := dotted(span) or command(span):
        return found
    sets = _SETS.match(span)
    return sets.group(1) if sets else None


def named(body: str) -> set[str]:
    """What a body names: its code spans, and the name each one stands for."""
    spans = code_spans(body)
    return {*spans, *(name for span in spans if (name := stands_for(span)))}


@functools.cache
def _listed() -> frozenset[str]:
    return frozenset(listed_tool_names(LISTING))


def mcp_place(name: str) -> str:
    """Where MCP serves an op: its tool on the context listing, `loom_op`, or nowhere."""
    if name in SYNTHETIC_TOOL_OPS:
        return "loom_search"
    if hidden_from_mcp(name, code_upload_tools=False):
        return NOWHERE
    tool = OPERATIONS_BY_NAME[name].mcp_tool_name
    return tool if tool in _listed() else "loom_op"


def _expanded(node: Any, defs: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """`node` and every schema it stands for: its reference, its alternatives, the items
    of an array and the values of a map."""
    if not isinstance(node, Mapping):
        return
    if ref := node.get("$ref"):
        yield from _expanded(defs[ref.rsplit("/", 1)[1]], defs)
        return
    yield node
    for key in ("anyOf", "oneOf", "allOf"):
        for child in node.get(key, ()):
            yield from _expanded(child, defs)
    for key in ("items", "additionalProperties"):
        yield from _expanded(node.get(key), defs)


def schema_at(schema: Mapping[str, Any], path: str) -> list[Mapping[str, Any]]:
    """The schemas of the property the dotted `path` names in `schema`, level by level,
    each expanded; none when a level lacks it."""
    defs = schema.get("$defs", {})
    level: list[Any] = [schema]
    for part in path.split("."):
        level = [
            node["properties"][part]
            for parent in level
            for node in _expanded(parent, defs)
            if part in node.get("properties", {})
        ]
    return [node for found in level for node in _expanded(found, defs)]


def schema_has(schema: Mapping[str, Any], path: str) -> bool:
    """Whether the dotted `path` names a property of `schema`, level by level."""
    return bool(schema_at(schema, path))


def _units(text: str) -> Iterator[str]:
    """The prose as the units a sentence starts in: each paragraph, list item and table
    cell, with headings, code spans, link targets and emphasis taken out. A code span
    reads as a lower-case word."""
    body = HEADING.sub("", prose(text))
    body = _LINK.sub(r"\1", re.sub(r"`[^`\n]+`", "x", body)).replace("**", "")
    unit: list[str] = []
    for line in (*body.splitlines(), ""):
        stripped = line.strip()
        if stripped and not stripped.startswith("|") and not _ITEM.match(stripped):
            unit.append(stripped)
            continue
        if unit:
            yield " ".join(unit)
        unit = [_ITEM.sub("", stripped)] if _ITEM.match(stripped) else []
        if stripped.startswith("|"):
            yield from cells(stripped)


def capitalised(text: str) -> list[str]:
    """The capitalised words of the prose that do not start a sentence."""
    found: list[str] = []
    for unit in _units(text):
        starts = {0, *(m.end() for m in _SENTENCE_END.finditer(unit))}
        found += [
            m.group(0)
            for m in _WORD.finditer(unit)
            if m.group(0)[0].isupper() and m.start() not in starts
        ]
    return found


def _ts_scope(name: str) -> re.Pattern[str]:
    """A TypeScript class or interface body to its closing brace, or an object literal on
    one line."""
    n = re.escape(name)
    body = r"^export (?:(?:class|interface) " + n + r"\b.*?^\}|const " + n + r" = \{.*?\})"
    return re.compile(body, re.M | re.S)


def _ts_member(name: str) -> re.Pattern[str]:
    """A member of a body (a method, a getter or a property) or of an object literal, with
    the type a getter returns or the name a property is set to."""
    lead = r"(?:^  (?:readonly |async |get )*|[{,] )"
    return re.compile(lead + re.escape(name) + r"\b(?:\(\): (\w+)| = (\w+))?", re.M)


def ts_reaches(source: str, path: list[str], scope: str = "Agent") -> bool:
    """Whether the TypeScript `scope` in `source` reaches `path` member by member, each name
    camel-cased: every member before the last a getter or a property whose type or value is
    a class or an object the source declares."""
    at: str | None = scope
    for part in path:
        body = _ts_scope(at).search(source) if at else None
        camel = re.sub(r"_(\w)", lambda m: m.group(1).upper(), part)
        member = _ts_member(camel).search(body.group(0)) if body else None
        if member is None:
            return False
        at = member.group(1) or member.group(2)
    return True


def _allowed(word: str) -> bool:
    return word in ALLOWED_PROPER or (word.endswith("s") and word[:-1] in ALLOWED_PROPER)


TEXT = GUIDE.read_text(encoding="utf-8")
ROWS = rows(TEXT)
SECTIONS = sections(TEXT)


def _of(kind: Kind) -> list[Row]:
    return [row for row in ROWS if row.kind == kind]


def test_the_guide_has_every_section_and_the_table() -> None:
    assert [int(n) for n in _NUMBERED.findall(TEXT)] == list(STEPS)
    at = [TEXT.find(f"\n{heading}\n") for heading in CLOSING]
    assert all(n > TEXT.find("\n## 12. ") for n in at), at
    assert at == sorted(at)
    assert {row.kind for row in ROWS} == set(get_args(Kind))


def test_every_op_row_is_registered() -> None:
    missing = [
        f"{row.name} (steps {row.steps})" for row in _of("op") if row.name not in OPERATIONS_BY_NAME
    ]
    assert not missing, f"not registered: {missing}"


def test_every_op_row_names_its_mcp_placement() -> None:
    wrong = {row.name: mcp_place(row.name) for row in _of("op") if row.where != mcp_place(row.name)}
    assert not wrong, f"the Where each op should read: {wrong}"


def test_every_setting_row_is_in_the_catalog() -> None:
    for row in _of("setting"):
        assert row.name in Settings.model_fields, row
        assert row.where == NOWHERE, row


def test_every_sdk_row_resolves() -> None:
    # Built without a server: the lazy parts (`audience`, `coverage`, `client`) send nothing.
    agent = loom.Agent("o", "n", "a", base_url="http://127.0.0.1:9", api_key="x", auto_run=False)
    typescript = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(TS_SDK.glob("*.ts"))
        if not path.name.endswith(".test.ts")
    )
    options = inspect.signature(loom.Agent).parameters
    for row in _of("SDK"):
        assert row.where in SDKS, row
        if row.name.startswith("agent."):
            path, scopes = row.name.split(".")[1:], ("Agent",)
            assert callable(functools.reduce(getattr, path, agent)), row
        else:
            path, scopes = [row.name], TS_OPTIONS
            assert row.name in options, row
        if "TypeScript" in row.where:
            reached = any(ts_reaches(typescript, path, scope) for scope in scopes)
            assert reached, f"{row.name}: not on the TypeScript {' or '.join(scopes)}"


def test_the_typescript_walk_follows_the_agents_members() -> None:
    source = (
        "export class Agent {\n"
        "  readonly coverage = coverage;\n"
        "  get audience(): MembershipCheck {\n"
        "    return new MembershipCheck();\n"
        "  }\n"
        "  async withAudience<T>(audience: string): Promise<T> {}\n"
        "}\n"
        "export class MembershipCheck {\n"
        "  async checkMembers(group: string): Promise<boolean> {}\n"
        "}\n"
        "export const coverage = { askerNote } as const;\n"
        "export function tools(): void {}\n"
        "export interface AgentOptions {\n"
        "  membershipCacheS?: number;\n"
        "}\n"
    )
    for path in ("with_audience", "audience.check_members", "coverage.asker_note"):
        assert ts_reaches(source, path.split(".")), path
    assert ts_reaches(source, ["membership_cache_s"], "AgentOptions")
    # A function outside the Agent, a method of another class and an option are not its
    # members.
    for path in ("tools", "check_members", "with_audience.check_members", "membership_cache_s"):
        assert not ts_reaches(source, path.split(".")), path


def test_every_command_row_parses() -> None:
    for row in _of("command"):
        words = shlex.split(row.name)
        # A row is a command; the prose's spans give its flags.
        assert words[0] == "loom" and command(row.name) == row.name, row
        # `loom` routes the words as `runs_sdk_command` decides, as console_faults does.
        assert row.where == ("SDK CLI" if runs_sdk_command(words[1:]) else "server CLI"), row
    # test_without_dashboard_guide checks the commands and flags every guide prints, its
    # inline spans included; its console lines are parsed only on the pages that test lists.
    assert not console_faults(GUIDE)


@functools.cache
def _schemas(name: str) -> tuple[Mapping[str, Any], ...]:
    """The schemas of the op's input and of its answer's declared fields: a model that
    serializes itself has no serialization schema to walk."""
    op = OPERATIONS_BY_NAME[name]
    models = [op.input_model, *([op.output_model] if op.output_model else [])]
    return tuple(model.model_json_schema() for model in models)


@functools.cache
def _server_literals(names: frozenset[str]) -> frozenset[str]:
    """Those of `names` that a `.py` file under server/ holds as a quoted string."""
    quoted = re.compile(r"[\"'](" + "|".join(map(re.escape, sorted(names))) + r")[\"']")
    return frozenset(
        found
        for path in (ROOT / "server").rglob("*.py")
        for found in quoted.findall(path.read_text(encoding="utf-8"))
    )


def test_every_field_row_is_in_its_op() -> None:
    for row in _of("field"):
        schemas = _schemas(row.where)
        assert any(schema_has(s, row.name) for s in schemas), f"{row.where} has no {row.name}"


def test_every_dotted_name_in_the_prose_is_a_table_row() -> None:
    names = {d for span in code_spans(TEXT) if (d := dotted(span))}
    assert not names - {row.name for row in ROWS}


def test_every_command_named_inline_is_a_command_row() -> None:
    commands = {c for span in code_spans(TEXT) if (c := command(span))}
    assert not commands - {row.name for row in _of("command")}


def test_every_setting_named_inline_is_a_setting_row() -> None:
    settings = {span for span in code_spans(TEXT) if span in Settings.model_fields}
    assert not settings - {row.name for row in _of("setting")}


def test_every_step_ends_with_its_surface() -> None:
    names = {row.name for row in ROWS}
    for n in STEPS:
        last = re.split(r"\n\s*\n", prose(SECTIONS[n]).strip())[-1]
        assert last.startswith(SURFACE), f"step {n} ends with {last[:60]!r}"
        assert named(last) & names or any(page in last for page in PAGES), f"step {n}: {last!r}"
    for row in ROWS:
        absent = [n for n in row.steps if row.name not in named(SECTIONS[n])]
        assert not absent, f"{row.name}: steps {absent} do not name it"


ANSWER_ROWS = answer_rows(TEXT)


def test_section_12_classes_each_answer_once() -> None:
    body = SECTIONS[12]
    assert body.index(f"\n{ANSWERS}\n") < body.rindex(f"\n{SURFACE}")
    assert {row.status for row in ANSWER_ROWS} == ANSWER_STATUSES
    # A reason is classed once among the refusals and once among the stored answers:
    # `derived_from_mirror` refuses a mirror a write declares, and is the reason a write
    # drawn from items it read one by one is kept or labelled.
    classed = Counter((row.status == STORED, r) for row in ANSWER_ROWS for r in row.reasons)
    assert not [reason for (_, reason), n in classed.items() if n > 1]


def test_kept_answers_are_the_withheld_reasons() -> None:
    stored = {r for row in ANSWER_ROWS if row.status == STORED for r in row.reasons}
    withheld = {
        value
        for schema in _schemas("memory.set")
        for node in schema_at(schema, "withheld.reason")
        for value in node.get("enum", ())
    }
    assert withheld and stored == withheld


def test_refused_reasons_are_raised() -> None:
    refused = [row for row in ANSWER_ROWS if row.status != STORED]
    assert {r for row in refused if row.status == REFUSED for r in row.reasons} == LABEL_REFUSALS
    named = frozenset(r for row in refused for r in row.reasons)
    raised = _server_literals(named)
    unraised = [f"{r} ({row.status})" for row in refused for r in row.reasons if r not in raised]
    assert not unraised, f"no server file raises {unraised}"


def test_the_answers_table_is_read_as_written() -> None:
    page = (
        "## 12. Write under labels\n\n{heading}\n\n"
        "| Answer | Reasons | What it means | What to do |\n| --- | --- | --- | --- |\n"
        "| {answer} | {reasons} | Stored. | Not an error. |\n\n**Surface:** x\n"
    )
    read = answer_rows(page.format(heading=ANSWERS, answer="200, `withheld`", reasons="`a`, `b`"))
    assert read == [AnswerRow(STORED, ("a", "b"))]
    for wrong in (
        {"heading": "### Answers", "answer": "200", "reasons": "`a`"},
        {"heading": ANSWERS, "answer": "404", "reasons": "`a`"},
        {"heading": ANSWERS, "answer": "200", "reasons": "none"},
    ):
        with pytest.raises(ValueError):
            answer_rows(page.format(**wrong))


def test_the_guide_names_no_product() -> None:
    assert not sorted({word for word in capitalised(TEXT) if not _allowed(word)})


def test_the_product_check_reads_link_text_and_skips_sentence_starts() -> None:
    page = (
        "It reads Loom. See [the Acme guide](x.md) and `Acme`.\n\n"
        "- Acme starts an item.\n\n| Acme | the Acme cell |\n"
    )
    assert capitalised(page) == ["Loom", "Acme", "Acme"]


# The steps whose Python blocks are the example file's, beside the worked example.
EXAMPLE_STEPS = (11, 12)


def test_the_guide_code_is_the_example_file() -> None:
    example = EXAMPLE.read_text(encoding="utf-8")
    shown = {"the worked example": section(GUIDE, "## Worked example")}
    shown |= {f"step {n}": SECTIONS[n] for n in EXAMPLE_STEPS}
    for where, body in shown.items():
        blocks = re.findall(r"^```python\n(.*?)^```", body, re.M | re.S)
        assert blocks, f"{where} shows no Python block"
        for block in blocks:
            assert textwrap.dedent(block) in example, f"{where}: {block[:60]!r}"


def test_the_guide_is_linked() -> None:
    for page in ("index.md", "headless-bots.md", "investigation-agent-memory.md"):
        targets = links(ROOT / "docs/guides" / page)
        assert any(t.split("#")[0] == GUIDE.name for t in targets), page


def test_headless_bots_states_the_writer_rule_per_credential_kind() -> None:
    found = table(HEADLESS, HEADLESS_TABLE, ["Credential", "Made by", "Writer rule"])
    rules = {row["Credential"]: _unquoted(row["Writer rule"]) for row in found}
    assert rules == {cell: writer_of(claims)[0] for cell, claims in CREDENTIALS.items()}
