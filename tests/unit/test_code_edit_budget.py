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
        with pytest.raises(ValidationError, match="token_budget="):
            pack_edit(answer, "src/cart.py:45", 300)
    with pytest.raises(ValidationError, match="token_budget="):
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
    from server.code.api.models_read import CodeReadWindow

    async def fake_verify(repo, org, ns, spans):
        spans[0].status = "complete"
        spans[0].indexed_commit = SHA
        spans[0].windows = [CodeReadWindow(start_line=10, end_line=10, text="<body f>")]

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", fake_verify)
    row = dict(edit_row("f", "Cart::checkout", "src/cart.py", end_line=10), indexed_commit="b" * 40)
    full = run_edit_context(EditRepo([row]), name="src/cart.py:10")
    assert "edit_budget" not in full.model_dump()
    out = run_edit_context(EditRepo([row]), name="src/cart.py:10", token_budget=600)
    assert out.definitions and out.edit_budget["indexed_commit"] == SHA
    assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json")) <= 600

    with pytest.raises(ValidationError, match="token_budget="):
        run_edit_context(EditRepo([row]), name="src/cart.py:10", token_budget=600, reply_chars=90)


def test_large_linked_lesson_counts_toward_total_omissions():
    answer = _answer()
    answer.lessons_left_out = 2
    answer.definitions[0].lessons = [{"excerpt": "short"}, {"excerpt": "x" * 8000}]
    out = pack_edit(answer, "src/cart.py:80", 400)
    assert out.edit_budget["omitted"]["lessons"] == 1
    assert out.lessons_left_out == 3
    assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json")) <= 400


@pytest.mark.parametrize("result", ["not_indexed", "different", "partial", "same"])
def test_a_shipment_during_source_verification_requires_a_retry(monkeypatch, result):
    from server.code.app import at_commit, shipments
    from server.core.errors import OverloadedError

    code_plane_on(monkeypatch)
    head = SHA

    class State:
        async def state_with_clock(self, org, names):
            return {"n": {"git_head": {"value": head}}}, 0

    async def resolve(*args, **kwargs):
        rnd = shipments.Round(State(), "o", before={"n": {"git_head": {"value": head}}})
        monkeypatch.setattr(shipments, "current", lambda org: rnd)
        return at_commit.AtCommit(sha=SHA, head=SHA, git_dir="", shipped=("o", "n"))

    async def advance(repo, org, ns, spans):
        from server.code.api.models_read import CodeReadWindow

        nonlocal head
        head = "c" * 40
        if result == "not_indexed":
            return
        spans[0].indexed_commit = head
        spans[0].status = "partial" if result == "partial" else "complete"
        spans[0].windows = [
            CodeReadWindow(
                start_line=10, end_line=10, text="<body f>" if result == "same" else "new"
            )
        ]

    monkeypatch.setattr(at_commit, "resolve", resolve)
    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", advance)
    row = edit_row("f", "Cart::checkout", "src/cart.py", end_line=10)
    with pytest.raises(OverloadedError, match="shipped index"):
        run_edit_context(
            EditRepo([row]),
            org="o",
            namespace="n",
            name="src/cart.py:10",
            at_commit=SHA,
            token_budget=600,
        )


@pytest.mark.parametrize("size", [1024, 1025])
@pytest.mark.asyncio
async def test_a_window_must_fit_the_read_input_contract(monkeypatch, size):
    from server.code.api.models_read import CodeReadInput, CodeReadWindow
    from server.code.app.symbol.edit_budget import pin_source

    answer = _answer()
    answer.edit_budget.clear()
    unit = answer.definitions[0]
    unit.path = ("a" * 199 + "/") * 5 + "x" * (size - 1003) + ".py"

    async def verify(repo, org, ns, spans):
        spans[0].status = "complete"
        spans[0].indexed_commit = SHA
        spans[0].windows = [CodeReadWindow(start_line=1, end_line=500, text=unit.body)]

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", verify)
    await pin_source(answer, EditRepo([]), "o", "n")
    if size == 1025:
        assert answer.edit_budget == {"source_unverified": True}
        with pytest.raises(ValidationError, match="token_budget="):
            pack_edit(answer, "Cart.checkout", 700)
    else:
        out = pack_edit(answer, "Cart.checkout", 700)
        read = CodeReadInput(
            path=unit.path,
            ranges=out.edit_budget["omitted_lines"],
            expected_commit=out.edit_budget["indexed_commit"],
        )
        assert read.path == unit.path and read.expected_commit == SHA


def test_error_budget_never_exceeds_the_cost_of_the_full_answer():
    answer = CodeSymbolOutput(
        definitions=[
            CodeUnit(path="a.py", body="def f():\n    return 1\n", start_line=1, end_line=2)
        ],
        edit_budget={"indexed_commit": SHA},
    )
    full = pack_edit(answer.model_copy(deep=True), "f", 500).tokens_returned
    with pytest.raises(ValidationError, match=f"token_budget={full}"):
        pack_edit(answer, "f", full - 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("ends_with_lf", [True, False])
async def test_window_uses_the_verified_final_line(monkeypatch, ends_with_lf):
    from server.code.api.models_read import CodeReadWindow
    from server.code.app.symbol.edit_budget import pin_source

    answer = _answer()
    answer.edit_budget.clear()
    unit = answer.definitions[0]
    raw = unit.body.removesuffix("\n")
    unit.body = raw if ends_with_lf else raw + "\n"
    verified = raw + "\n" if ends_with_lf else raw

    async def verify(repo, org, ns, spans):
        spans[0].status = "complete"
        spans[0].indexed_commit = SHA
        spans[0].windows = [CodeReadWindow(start_line=1, end_line=500, text=verified)]

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", verify)
    await pin_source(answer, EditRepo([]), "o", "n")
    out = pack_edit(answer, "src/cart.py:500", 350)
    window = out.definitions[0]
    assert window.granularity == "window" and window.end_line == 500
    assert (
        "".join(verified.splitlines(keepends=True)[: window.start_line - 1]) + window.body
        == verified
    )


@pytest.mark.parametrize("large_site", [False, True])
def test_a_large_first_test_does_not_crowd_out_all_test_evidence(large_site):
    answer = _answer()
    site = {
        "path": "tests/checkout.py",
        "line": 81,
        "evidence": "indirect_call",
        "via": {"path": "s.py", "line": 4},
    }
    if large_site:
        site["path"] = "a" * 4000
    second = {"path": "tests/other.py", "line": 109, "context": {"text": "checkout()"}}
    answer.definitions[0].examples = [dict(site, context={"text": "a" * 3500}), second]
    answer.definitions[0].callers = {"count": 1, "top": [{"path": "api.py"}]}
    out = pack_edit(answer, "src/cart.py:80", 600)
    unit = out.definitions[0]
    assert unit.examples == [second if large_site else site]
    assert unit.callers
    assert out.edit_budget["omitted"]["examples"] == 1
    assert out.edit_budget["omitted"].get("example_contexts", 0) == int(not large_site)
    assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json")) <= 600


@pytest.mark.parametrize("test_excerpt", ["checkout()", "x" * 3100, None])
def test_caller_excerpt_gives_way_before_the_test_site(test_excerpt):
    answer = _answer()
    via = {"path": "src/caller.py", "line": 3, "symbol": "checkout"}
    original = {
        "path": "tests/checkout.py",
        "line": 13,
        "evidence": "indirect_call",
        "via": dict(via, context={"text": "y" * 2200}),
    }
    if test_excerpt is not None:
        original["context"] = {"text": test_excerpt}
    answer.definitions[0].examples = [original]
    out = pack_edit(answer, "src/cart.py:80", 600)
    (site,) = out.definitions[0].examples
    assert site["via"] == via and site["line"] == 13 and "context" in original["via"]
    assert ("context" in site) == (test_excerpt == "checkout()")
    assert out.edit_budget["omitted"]["example_contexts"] == (
        2 if test_excerpt and len(test_excerpt) > 1000 else 1
    )
    assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json")) <= 600


@pytest.mark.parametrize("status", ["partial", "out_of_range"])
@pytest.mark.asyncio
async def test_verified_blob_shorter_than_the_definition_is_a_mismatch(monkeypatch, status):
    from server.code.app.symbol.edit_budget import pin_source

    async def short_file(repo, org, ns, spans):
        spans[0].status = status
        spans[0].indexed_commit = SHA

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", short_file)
    with pytest.raises(ValidationError, match="retained definition differ"):
        await pin_source(_answer(), EditRepo([]), "o", "n")


def test_a_short_definition_costs_less_than_its_omitted_ranges():
    unit = CodeUnit(
        path="src/calc.py",
        symbol="f",
        start_line=1,
        end_line=2,
        body="def f():\n    pass\n",
        examples=[{"path": "src/test.py", "line": 23, "context": {"text": "x" * 2000}}],
    )
    answer = CodeSymbolOutput(definitions=[unit], edit_budget={"indexed_commit": SHA})
    expected = answer.model_copy(deep=True)
    expected.definitions[0].examples = []
    expected.edit_budget["omitted"] = {"examples": 1}
    expected.tokens_returned = estimate_json_tokens(expected.model_dump(mode="json"))
    budget = estimate_json_tokens(expected.model_dump(mode="json"))
    with pytest.raises(ValidationError, match=f"token_budget={budget}\\."):
        pack_edit(answer.model_copy(deep=True), "src/calc.py:1", budget - 1)
    actual = pack_edit(answer, "src/calc.py:1", budget)
    assert actual.tokens_returned == budget
    assert actual.definitions[0].body == unit.body
    assert actual.edit_budget == expected.edit_budget


def test_local_read_keeps_the_verified_location_without_duplicating_the_body(monkeypatch):
    code_plane_on(monkeypatch)
    from server.code.api.models_read import CodeReadWindow

    async def verify(repo, org, ns, spans):
        spans[0].status = "complete"
        spans[0].indexed_commit = SHA
        spans[0].windows = [CodeReadWindow(start_line=10, end_line=10, text="<body f>")]

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", verify)
    row = dict(edit_row("f", "Cart::checkout", "src/cart.py", end_line=10), indexed_commit="b" * 40)
    args = dict(name="src/cart.py:10", source_mode="local_read")
    for budget in (0, 600):
        repo = EditRepo([row])
        out = run_edit_context(repo, token_budget=budget, **args)
        (trace,) = repo.traces
        assert trace["trace_run_id"] == out.trace_run_id
        assert trace["tokens_returned"] == out.tokens_returned
        assert trace["args"]["source_mode"] == "local_read"
        unit = out.definitions[0]
        assert not unit.body and not unit.body_hash and unit.elided
        assert unit.granularity == "card"
        assert unit.test_link_state == "unlinked"
        assert not out.read_sources
        assert out.edit_budget == {
            "source_mode": "local_read",
            "indexed_commit": SHA,
            "read_lines": [10, 10],
        }
        assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json"))
    with pytest.raises(ValidationError, match="token_budget="):
        run_edit_context(EditRepo([row]), reply_chars=55, **args)


def test_local_read_plan_keeps_test_evidence_and_uses_the_clue_for_the_window():
    from server.code.app.symbol.edit_budget import local_read

    answer = _answer()
    answer.edit_budget["match_line"] = 304
    local_read(answer, "")
    out = pack_edit(answer, "", 470)
    assert out.edit_budget["read_lines"] == [301, 307]
    assert out.definitions[0].examples[0]["line"] == 10
    assert not out.definitions[0].body and not out.read_sources
    assert out.tokens_returned <= 470


def test_local_read_never_promises_a_pin_for_unverified_or_ambiguous_targets():
    from server.code.app.symbol.edit_budget import local_read

    answer = _answer()
    answer.edit_budget = {}
    local_read(answer, "src/cart.py:240")
    assert answer.edit_budget["source_unverified"]
    assert "read_lines" not in answer.edit_budget and not answer.definitions[0].body
    answer = _answer()
    answer.ambiguous = True
    answer.definitions.append(answer.definitions[0].model_copy())
    local_read(answer, "src/cart.py:42")
    assert not any(u.body for u in answer.definitions)
    assert "read_lines" not in answer.edit_budget and answer.ambiguous


@pytest.mark.parametrize("kw", [{"names": ["a"]}, {"diff": "one"}])
def test_local_read_refuses_a_batch(monkeypatch, kw):
    code_plane_on(monkeypatch)
    with pytest.raises(ValidationError, match="local_read"):
        run_edit_context(EditRepo([]), source_mode="local_read", **kw)


def test_required_local_read_strips_the_indirect_caller_but_keeps_the_test():
    from server.code.app.symbol.edit_budget import local_read

    answer = _answer()
    test = answer.definitions[0].examples[0]
    test["via"] = {"path": "wrapper.py", "line": 9, "context": {"text": "return checkout()"}}
    local_read(answer, "src/cart.py:30")
    kept = answer.definitions[0].examples[0]
    assert kept["context"] == "test_checkout()"
    assert kept["via"] == {"path": "wrapper.py", "line": 9}


def test_declaration_clues_trace_the_served_cards(monkeypatch):
    from server.code.app.symbol import edit_target

    code_plane_on(monkeypatch)
    rows = [edit_row(k, k, k + ".py", end_line=10) for k in ("a", "b")]

    async def locate(_input):
        return edit_target.EditTarget(
            declarations=[
                edit_target.EditTarget(name=k, rows=[row])
                for k, row in zip(("a", "b"), rows, strict=True)
            ]
        )

    monkeypatch.setattr(edit_target, "locate_edit_target", locate)
    repo = EditRepo(rows)
    out = run_edit_context(repo, clues=["def a()", "def b()"], source_mode="local_read")
    assert len(out.definitions) == 2 and all(not unit.body for unit in out.definitions)
    (trace,) = [r for r in repo.traces if r["trace_run_id"] == out.trace_run_id]
    assert trace["args"]["source_mode"] == "local_read"
    assert trace["tokens_returned"] == out.tokens_returned


def test_a_second_spelling_adds_only_the_cost_of_its_test_links():
    from server.code.app.symbol.symbol import _cut_to_budget, _placed_definitions
    from server.code.domain.units import estimate_unit_tokens

    unit = CodeUnit(unit_id="fn", path="lib.py", symbol="run", body="code\n" * 200)
    linked = unit.model_copy(
        update={
            "test_link_state": "linked",
            "tests": [{"test_path": "tests/test_run.py", "why": "static_call"}],
        }
    )
    names = ["lib.py:1", "run"]
    reads = {
        name: CodeSymbolOutput(definitions=[record])
        for name, record in zip(names, (unit, linked), strict=True)
    }
    keys = {name: name for name in names}
    limit = estimate_unit_tokens(linked) + 2 * estimate_json_tokens([])
    kept, unread, cut = _cut_to_budget(names, keys, names, [], reads, limit - 1)
    assert kept == names[:1] and unread == names[1:]
    assert not cut[names[0]].definitions[0].tests
    kept, unread, cut = _cut_to_budget(names, keys, names, [], reads, limit)
    assert kept == names and not unread
    placed, targets = _placed_definitions(names, cut)
    assert len(placed) == 1 and len(targets) == 2
    assert placed[0].test_link_state == "linked" and placed[0].tests == linked.tests
