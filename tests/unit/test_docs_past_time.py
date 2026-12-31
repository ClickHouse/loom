"""The pages that describe time agree with the server on what a past-time read does.

The closed lists come from the code and the ops from the registry, so a new reason,
verdict, level, kind or op with a time field fails here until the feature page names it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import pytest

from server.core.past_time import _STANDING, GapReason, Kind, Level
from server.memory.domain.past_time import CHANGE_KINDS, Verdict
from server.operations.registry import ALL_OPERATIONS
from tests.unit.test_time_fields_registry import NO_COVERAGE, _time_fields
from tests.unit.tracked_files import ROOT, tracked

DOCS = ROOT / "docs"
FEATURE = DOCS / "features" / "memory" / "past-time-reads.md"
FEATURE_LINK = "past-time-reads.md"

# Sentences that say Loom keeps one clock or cannot read an overwritten value, and the
# names the pages do not give a past-time read.
NON_GOAL_LINES = (
    "Bi-temporal history.",
    "Bi-temporal reads",
    "transaction-time history is the version mirror",
    "A complete reconstruction of every overwritten value at an arbitrary transaction time",
    "it is not bi-temporal",
    "not a bi-temporal model",
    "not a second time axis",
    "Validity is valid-time only",
    "Validity is valid time only",
    "there is no separate transaction-time table",
    "valid time, not transaction time",
    "bitemporal validity",
    "`as_of` replay",
)

# The adapters and SDK READMEs that describe what a write does with dates.
SDK_FILES = (
    "sdk/python/README.md",
    "sdk/typescript/README.md",
    "sdk/python/loom/integrations/langgraph.py",
    "sdk/python/loom/integrations/strands.py",
    "sdk/typescript/src/integrations/strands.ts",
)

# Written by `scripts.codegen.docs_reference` from the wire models: the phrase in a field
# description is corrected in the model, not on the page.
GENERATED = DOCS / "reference" / "operations"

# The ops a past-time read is made of that carry no time field of their own.
PERIOD_OPS = (
    "memory.changes",
    "memory.amend",
    "memory.history",
    "namespace.history_coverage",
    "run.reliance",
    "run.list",
    "knowledge.inspect",
)

# Dotted names on the feature page that read like an op and are not one.
NOT_OPS = {"memory.sensitive_read": "the audit event a read of a `high` value leaves"}

# Each SDK reference page, and the file whose text names the missing-coverage error.
SDK_PAGES = {
    "python-sdk.md": ("PastTimeNotAnswered", "sdk/python/loom/errors.py"),
    "typescript-sdk.md": ("PastTimeNotAnswered", "sdk/typescript/src/index.ts"),
    "go-sdk.md": ("CodePastTimeNotAnswered", "sdk/go/client.go"),
    "rust-sdk.md": ("Error::PastTimeNotAnswered", "sdk/rust/src/error.rs"),
}


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _section(text: str, heading: str) -> str:
    """The text under `heading` up to the next heading of its level or above."""
    level = heading.split(" ", 1)[0]
    start = text.index(f"\n{heading}\n")
    stop = re.compile(rf"^#{{1,{len(level)}}} ", re.M).search(text, start + len(heading) + 2)
    return text[start : stop.start() if stop else len(text)]


def _code_in(text: str) -> set[str]:
    return set(re.findall(r"`([^`\n]+)`", text))


def _first_column(table: str) -> list[str]:
    """The backticked name that opens each data row of a table."""
    return re.findall(r"^\| `([a-z_]+)`", table, re.M)


def _english_pages() -> list[Path]:
    """The pages git tracks: a page the site's install or a local note leaves under
    `docs/` is not Loom's text."""
    pages = (ROOT / p for p in tracked("docs") if p.endswith(".md"))
    return [ROOT / "README.md", *(p for p in pages if GENERATED not in p.parents)]


def test_no_page_keeps_the_non_goal_lines() -> None:
    """Fails when a hand-written page, an SDK README or an adapter still says that Loom
    keeps one clock, or names a past-time read a replay or bi-temporal."""
    files = [*_english_pages(), *(ROOT / name for name in SDK_FILES)]
    kept = [
        f"{path.relative_to(ROOT)}: {line}"
        for path in files
        for line in NON_GOAL_LINES
        if _flat(line).lower() in _flat(path.read_text(encoding="utf-8")).lower()
    ]
    assert kept == []


def test_feature_page_lists_every_coverage_reason() -> None:
    """Fails when the reasons table lacks a reason the server can list, or names one it
    cannot."""
    page = FEATURE.read_text(encoding="utf-8")
    table = page[page.index("| Gap reason") :].split("\n\n", 1)[0]
    assert sorted(_first_column(table)) == sorted(get_args(GapReason))


@pytest.mark.parametrize(
    ("heading", "names"),
    [
        ("## Verdicts", get_args(Verdict)),
        ("## Coverage", get_args(Level)),
        ("## Coverage", get_args(Kind)),
        ("## Changes between two times", CHANGE_KINDS),
    ],
)
def test_feature_page_lists_every_verdict_level_kind_and_change(
    heading: str, names: tuple[str, ...]
) -> None:
    """Fails when the section that describes a closed list lacks one of its values."""
    named = _code_in(_section(FEATURE.read_text(encoding="utf-8"), heading))
    assert sorted(set(names) - named) == []


def test_verdicts_table_names_only_verdicts() -> None:
    """Fails when the verdicts table holds a row for a verdict the rule cannot answer."""
    section = _section(FEATURE.read_text(encoding="utf-8"), "## Verdicts")
    table = section[section.index("| Verdict") :].split("\n\n", 1)[0]
    assert sorted(_first_column(table)) == sorted(get_args(Verdict))


def test_feature_page_names_every_op_that_takes_a_time_field() -> None:
    """Fails when an op whose input has a time field, the exemptions included, or one of
    the period ops is not named on the feature page, or when the page names an op the
    registry lacks."""
    served = {op.name for op in ALL_OPERATIONS}
    timed = {op.name for op in ALL_OPERATIONS if _time_fields(op)}
    assert set(NO_COVERAGE) <= timed
    named = _code_in(FEATURE.read_text(encoding="utf-8"))
    assert sorted((timed | set(PERIOD_OPS)) - named) == []
    # A dotted lowercase name whose first part is a plane with ops is an op name.
    planes = {name.split(".", 1)[0] for name in served}
    op_like = {
        name
        for name in named
        if re.fullmatch(r"[a-z_]+(\.[a-z_]+)+", name) and name.split(".", 1)[0] in planes
    }
    assert sorted(op_like - served - set(NOT_OPS)) == []


def test_feature_page_holds_the_standing_sentences() -> None:
    """Fails when the page's two standing sentences differ from the ones the server
    ends every coverage sentence with."""
    assert _STANDING in _flat(FEATURE.read_text(encoding="utf-8"))
    assert _STANDING in _flat((DOCS / "features" / "dashboard.md").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("page", "heading"),
    [
        ("concepts/memory.md", "## Time"),
        ("glossary.md", None),
        ("getting-started/overview.md", None),
        ("architecture/system-overview.md", None),
        ("architecture/memory-architecture.md", None),
        ("features/memory/history-and-provenance.md", None),
        ("features/memory/writing.md", None),
        ("features/dashboard.md", "### Reading a past time"),
    ],
)
def test_pages_that_describe_time_link_the_feature_page(page: str, heading: str | None) -> None:
    """Fails when a page that describes time, or its section on time, has no link to
    the feature page."""
    text = (DOCS / page).read_text(encoding="utf-8")
    if heading is not None:
        text = _section(text, heading)
    assert re.search(rf"\]\([^)]*{re.escape(FEATURE_LINK)}[#)]", text), page


def test_glossary_holds_the_time_entries_in_order() -> None:
    """Fails when one of the four entries on time is missing or the glossary's entries
    are out of alphabetical order."""
    text = (DOCS / "glossary.md").read_text(encoding="utf-8")
    terms = re.findall(r"^\*\*([^*]+)\*\* — ", text, re.M)
    for term in ("Coverage statement", "Past-time read", "Record time", "Valid time"):
        assert term in terms, term
    # Letters decide the order: a term in code formatting sorts by its name.
    assert terms == sorted(terms, key=lambda term: term.replace("`", "").casefold())


@pytest.mark.parametrize("page", sorted(SDK_PAGES))
def test_sdk_pages_name_the_missing_coverage_error(page: str) -> None:
    """Fails when an SDK reference page lacks the error its client raises for an answer
    with no coverage, or names it while that SDK's source does not."""
    name, source = SDK_PAGES[page]
    assert name in (DOCS / "reference" / page).read_text(encoding="utf-8")
    assert name.rsplit("::", 1)[-1] in (ROOT / source).read_text(encoding="utf-8")


def test_the_memory_skill_names_fields_its_tools_have() -> None:
    """Fails when the skill's reference lacks one of the two time fields, or when either
    is not an input field of the ops behind the two tools it names."""
    skill = ROOT / "integrations" / "claude-code-plugin" / "skills" / "loom-memory"
    reference = _code_in(
        _section((skill / "reference.md").read_text(encoding="utf-8"), "## Reading the past")
    )
    by_name = {op.name: op for op in ALL_OPERATIONS}
    for field in ("known_as_of", "as_of"):
        assert field in reference, field
        for op in ("search.query", "memory.get"):
            assert field in by_name[op].input_model.model_fields, (op, field)
    # Every op the section sends through `loom_op` is served.
    dotted = {name for name in reference if re.fullmatch(r"[a-z_]+(\.[a-z_]+)+", name)}
    assert sorted(dotted - set(by_name)) == []
