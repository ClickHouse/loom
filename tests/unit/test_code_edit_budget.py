"""A single edit's token allowance covers the complete operation payload."""

from __future__ import annotations

import pytest

from server.code.api.models_symbol import CodeEditReadSource, CodeSymbolOutput
from server.code.app.symbol.edit_budget import pack_edit
from server.code.domain.units import CodeUnit, estimate_json_tokens
from server.core.errors import ValidationError
from tests.unit.code_edit_fakes import EditRepo, code_plane_on, edit_row, run_edit_context

SHA = "a" * 40


def _answer() -> CodeSymbolOutput:
    source = CodeUnit(
        path="src/cart.py",
        symbol="Cart.checkout",
        signature="def checkout(self):",
        body="".join(f"  item_{n} = items[{n}]\n" for n in range(1, 501)),
        body_hash="whole",
        start_line=1,
        end_line=500,
        examples=[
            {"path": "tests/cart.py", "line": 10, "context": "test_checkout()"},
            {"path": "tests/other.py", "context": "x" * 5000},
        ],
        callers={"count": 30, "top": [{"path": "x" * 3000}]},
    )
    related = CodeEditReadSource(
        qualified_name="Cart.user",
        path="src/user.py",
        start_line=1,
        end_line=1,
        commit=SHA,
        body="x" * 3000,
        sites=[],
    )
    return CodeSymbolOutput(
        definitions=[source], read_sources=[related], edit_budget={"indexed_commit": SHA}
    )


def test_single_edit_counts_every_block_and_returns_exact_ranges():
    answer = _answer()
    original = answer.definitions[0]
    result = pack_edit(answer, "src/cart.py:80", 350)
    unit = result.definitions[0]
    assert result.tokens_returned == estimate_json_tokens(result.model_dump(mode="json")) <= 350
    assert unit.granularity == "window" and not unit.body_hash
    assert unit.start_line < 80 < unit.end_line
    assert unit.signature == original.signature and unit.path == original.path
    assert unit.body == "".join(
        original.body.splitlines(keepends=True)[unit.start_line - 1 : unit.end_line]
    )
    assert result.edit_budget["omitted_lines"] == [
        [1, unit.start_line - 1],
        [unit.end_line + 1, 500],
    ]
    assert result.edit_budget["indexed_commit"] == SHA
    assert unit.examples == original.examples[:1]
    assert not unit.callers and not result.read_sources
    assert result.edit_budget["omitted"] == {"examples": 1, "callers": 1, "read_sources": 1}


@pytest.mark.parametrize("line", [1, 80, 500])
def test_clue_line_and_changed_line_use_indexed_coordinates(line):
    for clue in (True, False):
        answer = _answer()
        if clue:
            answer.edit_budget["match_line"] = line
        else:
            answer.at_commit = {
                "sha": "b" * 40,
                "head": SHA,
                "names": [
                    {
                        "name": "old.py:4",
                        "at_head": f"src/cart.py:{line}",
                        "line_changed_since_at": True,
                    }
                ],
            }
        result = pack_edit(answer, "" if clue else "old.py:4", 310)
        unit = result.definitions[0]
        assert unit.start_line <= line <= unit.end_line
        assert f"item_{line} =" in unit.body
        assert result.tokens_returned == estimate_json_tokens(result.model_dump(mode="json")) <= 310
        if not clue:
            assert result.at_commit["names"][0]["line_changed_since_at"]


def test_uncertain_or_unavailable_evidence_never_turns_into_a_window():
    for updates in (
        {"ambiguous": True},
        {"edit_budget": {}},
        {"edit_targets": [], "ambiguous": True, "candidates": [{"path": "b.py"}]},
    ):
        answer = _answer().model_copy(update=updates)
        with pytest.raises(ValidationError, match="at least"):
            pack_edit(answer, "src/cart.py:45", 300)
    with pytest.raises(ValidationError, match="at least"):
        pack_edit(_answer(), "src/cart.py:45", 5)
    out = CodeSymbolOutput(
        definitions=[], ambiguous=True, candidates=[{"path": "a"}, {"path": "b"}]
    )
    assert pack_edit(out, "", 300).ambiguous and len(out.candidates) == 2


def test_no_budget_does_not_repackage():
    answer = _answer()
    before = answer.model_dump()
    assert pack_edit(answer, "src/cart.py:1", 0).model_dump() == before


def test_handler_prices_the_final_envelope(monkeypatch):
    code_plane_on(monkeypatch)
    row = dict(edit_row("f", "Cart::checkout", "src/cart.py"), indexed_commit=SHA)
    full = run_edit_context(EditRepo([row]), name="src/cart.py:12")
    assert "edit_budget" not in full.model_dump()
    out = run_edit_context(EditRepo([row]), name="src/cart.py:12", token_budget=600)
    assert out.definitions and out.edit_budget["indexed_commit"] == SHA
    assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json")) <= 600

    with pytest.raises(ValidationError, match="at least"):
        run_edit_context(EditRepo([row]), name="src/cart.py:12", token_budget=600, reply_chars=90)


@pytest.mark.asyncio
async def test_revision_comes_from_the_retained_lines_not_the_symbol_row():
    from server.code.app.symbol.resolve import symbol_body

    class Repo:
        async def source_chunks_for_span(self, *args, with_revision=False, owner=None):
            assert with_revision
            return [
                dict(
                    start_line=1,
                    end_line=1,
                    content="def f(): pass",
                    scope="f",
                    kind="function",
                    symbol_ids=["f"],
                    indexed_commit=SHA,
                )
            ]

    revisions = {}
    row = dict(edit_row("f", "f", "cart.py", start_line=1, end_line=1), indexed_commit="b" * 40)
    text = await symbol_body(Repo(), "org", "ns", row, model="m", revisions=revisions)
    assert text.strip() == "def f(): pass"
    assert revisions == {"f": SHA}
