"""A numbered answer preserves physical lines and prices its presentation."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.code.api.models_read import CodeReadWindow
from server.code.api.models_symbol import CodeEditContextInput, CodeEditReadSource, CodeSymbolInput
from server.code.app.symbol import symbol
from server.code.app.symbol.numbered import numbered_unit
from server.code.domain.units import CodeUnit, estimate_json_tokens, estimate_unit_tokens
from tests.unit.code_edit_fakes import EditRepo, code_plane_on, edit_row

SHA = "a" * 40


def _install(monkeypatch, raw):
    code_plane_on(monkeypatch)
    repo = EditRepo(
        [
            edit_row("f", "Cart::run", "src/cart.py", end_line=9 + len(raw)),
            edit_row("g", "Other::run", "src/other.py", end_line=9 + len(raw)),
        ]
    )
    monkeypatch.setattr(symbol, "CodeRepo", lambda: repo)
    monkeypatch.setattr(symbol, "symbol_body", AsyncMock(return_value="".join(raw)))
    monkeypatch.setattr(symbol, "schedule_code_trace", lambda **kw: repo.traces.append(kw))
    return repo


@pytest.mark.parametrize("numbered", [False, True])
async def test_complete_bodies_keep_physical_lines_and_raw_default(monkeypatch, numbered):
    raw = ["def run():\r\n", "\t# first\u2028second\n", "\n", "    return 1"]
    _install(monkeypatch, raw)
    expected = "10\tdef run():\r\n11\t\t# first\u2028second\n12\t\n13\t    return 1"
    fields = {"source_mode": "numbered"} if numbered else {}
    direct = await symbol.handle_code_symbol(
        CodeSymbolInput(
            name="src/cart.py:11",
            include_lessons=False,
            include_history=False,
            include_examples=False,
            lead=False,
            **fields,
        )
    )
    batch = await symbol.handle_code_edit_context(
        CodeEditContextInput(
            names=["src/cart.py:10", "src/cart.py:12", "src/other.py:11"],
            include_lessons=False,
            include_related_source=False,
            **fields,
        )
    )
    assert len(direct.definitions) == 1 and len(batch.definitions) == 2
    for unit in direct.definitions + batch.definitions:
        assert unit.body == (expected if numbered else "".join(raw))
        assert (unit.start_line, unit.end_line) == (10, 13)
    assert [t.definition_indices for t in batch.edit_targets] == [[0], [0], [1]]


@pytest.mark.parametrize("clue", [False, True])
async def test_numbered_window_uses_verified_bytes_and_counts_prefixes(monkeypatch, clue):
    from server.code.app.symbol import edit_target

    raw = [f"    line({i})\n" for i in range(10, 510)]
    repo = _install(monkeypatch, raw)

    async def verify(repo, org, ns, spans):
        (span,) = spans
        span.status, span.indexed_commit = "complete", SHA
        span.windows = [CodeReadWindow(start_line=10, end_line=509, text="".join(raw))]

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", verify)
    if clue:
        match = dict(path="src/cart.py", line=80, text="line(80)")
        target = edit_target.EditTarget(
            name="Cart::run", revision=SHA, rows=repo.rows[:1], matches=[match]
        )
        monkeypatch.setattr(edit_target, "locate_edit_target", AsyncMock(return_value=target))
    answer = await symbol.handle_code_edit_context(
        CodeEditContextInput(
            name="" if clue else "src/cart.py:80",
            clues=["line(80)"] if clue else [],
            source_mode="numbered",
            token_budget=600,
            include_lessons=False,
            include_related_source=False,
        )
    )
    (unit,) = answer.definitions
    assert unit.granularity == "window" and unit.start_line <= 80 <= unit.end_line
    assert unit.body == "".join(
        f"{i}\t{raw[i - 10]}" for i in range(unit.start_line, unit.end_line + 1)
    )
    if clue:
        assert answer.edit_budget["match_line"] == 80
    assert answer.edit_budget["indexed_commit"] == SHA
    assert answer.edit_budget["omitted_lines"] == [
        [10, unit.start_line - 1],
        [unit.end_line + 1, 509],
    ]
    assert answer.tokens_returned == estimate_json_tokens(answer.model_dump(mode="json")) <= 600
    assert repo.traces[-1]["tokens_returned"] == answer.tokens_returned


async def test_numbered_related_source_retains_its_own_coordinates(monkeypatch):
    _install(monkeypatch, ["return 3\n"])
    related = CodeEditReadSource(
        qualified_name="Cart::label",
        path="src/labels.py",
        start_line=40,
        end_line=41,
        commit=SHA,
        sites=[],
        body="def label():\n    return 3\n",
    )
    monkeypatch.setattr(symbol, "read_sources_for_definitions", AsyncMock(return_value=[related]))
    result = await symbol.handle_code_edit_context(
        CodeEditContextInput(name="src/cart.py:10", source_mode="numbered", include_lessons=False)
    )
    assert result.definitions[0].body == "10\treturn 3\n"
    assert (
        result.read_sources
        and result.read_sources[0].body == "40\tdef label():\n41\t    return 3\n"
    )
    assert related.body.startswith("def")
    assert result.tokens_returned == estimate_json_tokens(result.model_dump(mode="json"))


async def test_numbered_batch_accounts_for_prefixes_before_cutting_names(monkeypatch):
    _install(monkeypatch, ["    line()\n"] * 120)
    args = dict(
        names=["src/cart.py:10", "src/other.py:10"],
        include_lessons=False,
        include_related_source=False,
    )
    full = await symbol.handle_code_edit_context(CodeEditContextInput(**args))
    budget = sum(estimate_unit_tokens(u) for u in full.definitions) + 20
    raw = await symbol.handle_code_edit_context(CodeEditContextInput(**args, token_budget=budget))
    out = await symbol.handle_code_edit_context(
        CodeEditContextInput(**args, token_budget=budget, source_mode="numbered")
    )
    assert len(raw.definitions) == 2 and not raw.names_not_read
    assert len(out.definitions) == 1 and out.names_not_read == ["src/other.py:10"]


def test_skeletons_and_unmapped_lines_never_get_invented_numbers():
    unit = CodeUnit(path="src/cart.py", start_line=12, end_line=50, body="class Cart: ...")
    skeleton = unit.model_copy(update={"granularity": "skeleton"})
    assert numbered_unit(skeleton).body == skeleton.body
    assert numbered_unit(unit).elided and not numbered_unit(unit).body


async def test_numbered_ambiguous_clue_preserves_all_locations(monkeypatch):
    from server.code.app.symbol import edit_target

    _install(monkeypatch, ["return 3\n"])
    candidates = [dict(path=path, start_line=10, end_line=10) for path in ["a.py", "b.py"]]
    target = edit_target.EditTarget(candidates=candidates)
    monkeypatch.setattr(edit_target, "locate_edit_target", AsyncMock(return_value=target))
    answer = await symbol.handle_code_edit_context(
        CodeEditContextInput(
            clues=["return 3"],
            source_mode="numbered",
            token_budget=600,
        )
    )
    assert answer.ambiguous and not answer.definitions
    assert answer.candidates == candidates
    assert answer.tokens_returned == estimate_json_tokens(answer.model_dump(mode="json")) <= 600


def test_coding_mcp_lists_the_edit_budget_for_named_targets_and_clues():
    from tests.unit.mcp_listing import listed_tools

    schema = listed_tools("coding", code=True)["loom_code_edit_context"]["inputSchema"]
    fields = schema["properties"]
    assert "name" in fields and "clues" in fields
    assert fields["token_budget"]["default"] == fields["token_budget"]["minimum"] == 0


def test_mcp_help_names_the_numbered_source_option():
    from server.transport.mcp_op import catalog

    for name in ("code.symbol", "code.edit_context"):
        entry = next(row for row in catalog(name)["ops"] if row["op"] == name)
        assert "source_mode" in entry["optional"]
