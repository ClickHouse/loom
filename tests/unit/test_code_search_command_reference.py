"""A command reference can explain a default missing from the leading functions."""

from __future__ import annotations

from typing import Any, cast

import pytest

from server.code.app import risk
from server.code.app.search import CodeSearchResult, search
from server.code.app.search.command_reference import place_command_reference
from server.code.app.search.state import _SearchState
from server.code.domain.units import estimate_unit_tokens
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row

_ARCHIVE = (
    "In a clean workspace I run ship -p data /input/batch.pack.zip. "
    "With a successful export, which items are created and where are they written?"
)
_SWITCH = "When I run `ship export --compact`, what does it print by default?"
_RULE = "For a .pack.zip input the report is written beside the archive."
_REFERENCE = (
    "Command reference\n=================\n\n"
    f"{_RULE}\n\nUsage: ship -p data INPUT\n\n"
    "ship export --compact prints one summary line by default.\n\n"
    + ("Other options are described below.\n" * 90)
)


class _Commands(ChunkRepo):
    def __init__(self, text: str = _REFERENCE, path: str = "docs/reference/commands.rst") -> None:
        self.guide = {
            **chunk_row("guide", path, "", 1),
            "kind": "other",
            "content": text,
            "end_line": len(text.splitlines()),
        }
        self.functions = [
            {
                **chunk_row(name, f"src/{name}.py", f"app::{name}", 1),
                "content": f"def {name}(items):\n" + "    items = convert(items)\n" * 36,
                "end_line": 37,
            }
            for name in ("export", "parse", "collect", "prepare", "format", "commit")
        ]
        self.vector = [*self.functions[:2], self.guide, *self.functions[2:]]

    async def lexical_search_chunks(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        rows = [self.guide, *self.functions]
        return [dict(row, lex_score=10 - i) for i, row in enumerate(rows)]

    async def vector_search_chunks(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [dict(row, distance=0.1 + i / 100) for i, row in enumerate(self.vector)]

    async def pr_corpus_stats(self, org: str, ns: str, tokens: list[str], **kw: Any) -> Any:
        return [0] * len(tokens), 0

    async def symbols_named(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def definition_chunks(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def live_paths_named(self, *a: Any, **kw: Any) -> list[str]:
        return []


async def _find(repo: _Commands, query: str, **options: Any) -> CodeSearchResult:
    return await search(
        cast(Any, repo),
        "acme",
        "code-ship",
        query=query,
        embedding_model="commands",
        embedder=Embedder(),
        rerank_endpoint="none",
        **options,
    )


@pytest.mark.parametrize(
    "query",
    [
        _ARCHIVE,
        _SWITCH,
        _ARCHIVE.replace("batch.pack.zip", "batch-1.2.pack.zip on a valid input"),
    ],
)
async def test_the_first_page_includes_the_rule_and_keeps_the_leading_function(query: str) -> None:
    repo = _Commands()
    budget = 2400 - risk.reserve_for(5)
    result = await _find(repo, query, token_budget=budget)
    assert result.units[0].unit_id == "export" and result.units[0].body
    guide = result.units[1]
    assert guide.unit_id == "guide" and guide.body == _REFERENCE
    assert (guide.lexical_rank, guide.vector_rank) == (1, 3)
    assert len(result.units) == 5
    assert result.tokens_returned == sum(map(estimate_unit_tokens, result.units)) <= budget
    assert "command_reference" in result.score_explanation
    assert len({u.unit_id for u in result.pool}) == 7
    retry = await _find(repo, query, top_k=7, page_offset=5)
    assert retry.pool == result.pool and retry.units == result.pool[5:]
    cards = await _find(repo, query, bodies="none")
    assert cards.pool == result.pool and all(u.elided for u in cards.units)


@pytest.mark.parametrize(
    "query",
    [
        "Which test verifies the output when I run ship export --compact?",
        "Which callers print the output when I run ship export --compact?",
        "Which module writes the output when I run ship export --compact?",
        "When I run ship export --compact, where is the output written in the source code?",
        "When I run ship export --compact, where is the output written in the codebase?",
        "Which class writes the output when I run ship export --compact?",
        "I run ship export --compact. Which line numbers control the output?",
        "I run ship export --compact. Which script writes stdout?",
        "I run ship export --compact. What line writes to stdout?",
        "I run ship export --compact. Which package prints the output?",
        "Where is the output defined when I run ship export --compact?",
        "I run ship export --compact. What does convert(items) print?",
        "I run ship export --compact. What does src/parse.py return?",
        "I run ship export --compact --verbose. What does it print?",
        "I run ship export --compact and run ship export --json. What does each print?",
        "I run ship -p data /input/batch.zip. Which output is created?",
        "I run ship -p data /input/batch.pack. Which output is created?",
        "I run ship export --compactly. What does it print?",
        "I run airship export --compact. What does it print?",
        "I run ship export --compact. What calls the parser before it prints the output?",
    ],
)
async def test_a_lookup_or_a_different_invocation_keeps_the_order(query: str) -> None:
    result = await _find(_Commands(), query)
    assert "command_reference" not in result.score_explanation
    assert "guide" not in {u.unit_id for u in result.units}


@pytest.mark.parametrize(
    "text",
    [
        "- ship export --compact\n- ship report --compact prints a summary.",
        "| ship export --compact | Enabled |\n| ship report --compact | Prints a summary |",
        "ship export --compact=false prints one complete summary.",
        "ship export --compact > output.txt",
        "ship export --compact | tee output.txt",
        "ship export --compact false prints a summary",
        "ship export --compact 2> outputs.log",
        "ship export --compact; ship report prints a summary.",
        "ship export --compact or ship report --compact prints an empty line.",
        "With `-n`, ship export --compact prints an empty line.",
        "With ``--dry-run``, ship export --compact prints an empty line.",
    ],
)
async def test_the_output_rule_must_belong_to_the_same_invocation(text: str) -> None:
    result = await _find(_Commands(text=text), _SWITCH)
    assert "command_reference" not in result.score_explanation


@pytest.mark.parametrize(
    ("query", "text"),
    [
        (
            "When I run `ship export --format json`, what does it print by default?",
            "ship export --format csv prints a table.",
        ),
        (
            "When I run ship export --format json, what does it print by default?",
            "ship export --format prints a table.",
        ),
        (
            "I run ship /tmp/report.zip. What output is created?",
            "ship verify checks a .zip archive and prints one summary line.",
        ),
        (
            "I run ship create /tmp/report.zip. What output is created?",
            "Usage: ship create <input>.zip",
        ),
        (
            "I run ship /tmp/report.zip. What output is created?",
            "With `--dry-run`, ship data.zip prints one line.",
        ),
        (
            "I run unpack /tmp/report.gz. What output is created?",
            "unpack sample.tar.gz creates a directory with the extracted files.",
        ),
        (
            "I run unpack /tmp/report.tar.gz. What output is created?",
            "unpack document.gz creates a single extracted file.",
        ),
        (
            "I run sqlite3 data.db .dump. What does it print by default?",
            "sqlite3 example.db prints an interactive prompt by default.",
        ),
        (
            "I run ship /tmp/report.zip report.xml. What output is created?",
            "ship data.zip prints one line.",
        ),
        (
            "I run ship /tmp/report.zip > out. What output is created?",
            "ship data.zip prints one line.",
        ),
    ],
)
async def test_argument_values_and_usage_lines_are_not_output_rules(query: str, text: str) -> None:
    result = await _find(_Commands(text=text), query)
    assert "command_reference" not in result.score_explanation


@pytest.mark.parametrize("suffix", [".zip", ".tar.gz"])
async def test_a_bare_command_needs_an_example_with_the_input_type(suffix: str) -> None:
    result = await _find(
        _Commands(text=f"ship data{suffix} prints one line."),
        f"I run ship /tmp/report{suffix}. What output is created?",
    )
    assert "command_reference" in result.score_explanation


@pytest.mark.parametrize(
    "guide",
    [
        "Usage: ship -p data INPUT\n\nship verify checks a .pack.zip archive and prints one summary line.",
        "ship -p data --dry-run prints a summary for .pack.zip archives.",
        f"Usage: ship -p data --dry-run INPUT\n\n{_RULE}",
        "Usage: ship -p data INPUT\n\nWith --dry-run a .pack.zip archive prints a summary.",
        "Usage: ship -p data INPUT\n\nWith `--dry-run` a .pack.zip archive prints a summary.",
        "Usage: ship -p data INPUT\n\nWith ``--dry-run`` a .pack.zip archive prints a summary.",
        "Usage: ship -p data INPUT\n\nAccepts .pack.zip as input. A .tar input writes a report.",
        "Usage: ship -p data INPUT\n\nAccepts .pack.zip as input. With -n the report is written first.",
        "Usage: ship -p data INPUT\n\nAccepts .pack.zip as input. The default for .tar is a table.",
        "Usage: ship -p data INPUT\n\nReads .pack.zip or .tar and writes reports for .tar only.",
        "Usage: ship -p data INPUT\n\nAccepts .pack.zip inputs. The default --retries is 3.",
        "Usage: ship -p data INPUT\n\nAccepts .pack.zip inputs. The default --output-retries is 3.",
        f"Usage: ship verify INPUT\n\n{_RULE}\n\nUsage: ship -p data INPUT\n\nFiles are uploaded.",
        f":prog: ship -p data\n\n{_RULE}\n\n:prog: ship verify",
        "Usage: ship -p data INPUT\n\nship -p data --dry-run prints a summary for .pack.zip archives.",
    ],
)
async def test_a_neighboring_rule_cannot_describe_a_different_invocation(guide: str) -> None:
    result = await _find(_Commands(text=guide), _ARCHIVE)
    assert "command_reference" not in result.score_explanation


@pytest.mark.parametrize("option", ["destination", "output-dir", "outdir"])
async def test_a_default_for_the_input_can_name_the_output_setting(option: str) -> None:
    guide = (
        "A .pack.zip input contains the data. The command reads the archive. "
        f"The default ``--{option}`` is the directory of the archive. "
        "``--verify`` checks the archive first.\n\n:prog: ship -p data"
    )
    result = await _find(_Commands(text=guide), _ARCHIVE)
    assert "command_reference" in result.score_explanation


async def test_a_command_example_alone_or_a_single_strong_leg_is_insufficient() -> None:
    example = _Commands(text="ship export --compact\n\nOther modes change the output.")
    other = _Commands(text="Usage: ship export\n\nship report --compact prints a table.")
    history = _Commands(path="docs/changes.md")
    weak = _Commands()
    weak.vector = [*weak.functions, weak.guide]
    for repo in (example, other, history, weak):
        result = await _find(repo, _SWITCH)
        assert "guide" not in {u.unit_id for u in result.units}


async def test_an_ambiguous_reference_or_a_previous_selection_keeps_the_pool() -> None:
    source = await _find(_Commands(), _SWITCH, kind_prior="flat")
    ranked = source.pool
    state = _SearchState(
        result=CodeSearchResult(),
        work={},
        model="commands",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )
    guide = next(u for u in ranked if u.unit_id == "guide")
    other = guide.model_copy(
        update={"unit_id": "other", "path": "README.md", "lexical_rank": 4, "vector_rank": 4}
    )
    both = [*ranked, other]
    assert place_command_reference(state, both, _SWITCH) is both
    state.definition_rows = [{"chunk_id": ranked[1].unit_id, "symbol_ids": ["item"]}]
    assert place_command_reference(state, ranked, _SWITCH) is ranked
    state.definition_rows = []
    state.body_group = ("export", "parse")
    assert place_command_reference(state, ranked, _SWITCH) is ranked
    state.body_group = ()
    state.result.score_explanation_extra = "related_methods=2"
    assert place_command_reference(state, ranked, _SWITCH) is ranked
    state.result.score_explanation_extra = ""
    state.reranked = frozenset({"export", "parse"})
    assert place_command_reference(state, ranked, _SWITCH) is ranked
    state.reranked = frozenset()
    moved = place_command_reference(state, ranked, _SWITCH)
    assert moved[1].unit_id == "guide" and moved[0] is ranked[0]
    assert [u.score for u in moved] == [u.score for u in ranked]
    assert [u.unit_id for u in moved if u.unit_id != "guide"] == [
        u.unit_id for u in ranked if u.unit_id != "guide"
    ]
