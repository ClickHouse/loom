"""A matching test can lead from quoted messages to an implementation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import pytest
from loom import file_behaviors, file_test_preview
from loom import file_passage_terms as terms
from loom.file_selection import FileSelection
from loom.file_sources import SourceCatalog, _digest

from tests.unit.test_sdk_file_field_comparison import _HEAD, _case

_QUERY = (
    "My package is heavier after wrapping. Where does checkout apply a surcharge? "
    "Which discount takes priority?"
)
_NAME = "TestSurchargeWithDiscount"
_PATH = "fees.go"
_FILES = {
    _PATH: """package billing
func rate(item Item) int {
    if item.Surcharge > item.Discount {
        return item.Surcharge
    }
    return item.Discount
}
""",
    "manifest.go": """package billing
func text() string {
    return "checkout may apply a surcharge"
}
""",
    "report.go": """package billing
func banner() string {
    return "discount takes priority"
}
""",
}


def _test(name: str = _NAME, **changes: Any) -> dict[str, Any]:
    return (
        dict(
            path="fees_test.go",
            symbol=f"/.billing::{name}",
            body=f"2\tfunc {name}(t *testing.T) {{\n",
            kind="function",
            start_line=2,
            end_line=4,
            granularity="preview",
            elided=False,
            next=f"code.read expected_commit={_HEAD}",
            via="both",
            vector_rank=1,
            lexical_rank=4,
        )
        | changes
    )


def _choice(
    *,
    query: str = _QUERY,
    test: dict[str, Any] | None = None,
    files: dict[str, str] = _FILES,
) -> FileSelection:
    rows = [test or _test()]
    for i, path in enumerate(("manifest.go", "report.go"), 2):
        source = files[path].splitlines()
        rows.append(
            dict(
                _test(),
                path=path,
                symbol="",
                body=f"2\t{source[1]}\n3\t{source[2]}\n",
                vector_rank=i,
                lexical_rank=i - 1,
            )
        )
    return FileSelection(
        None,
        None,
        dict(as_of=dict(status="fresh", commit=_HEAD), retrieval_risk="low", results=rows),
        (),
        _namespace="source",
        _request=("org", _digest(query)),
    )


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _QUERY.replace("Which discount", "If the price changes, which discount"),
        _QUERY.replace("Which discount", "If a surcharge and a discount apply, which one"),
    ],
)
def test_leading_test_adds_implementation_lines_without_choosing_an_answer(query: str) -> None:
    index = _case(_FILES, query=query, linked=False).sources
    choice = _choice(query=query)
    saved = deepcopy(choice)
    pair, lines = choice.inspect_preview(query, sources=index, texts=_FILES, expected_commit=_HEAD)
    assert pair is None and not choice.shortlist and saved == choice
    assert [p for p, _ in lines] == [_PATH, "manifest.go", "report.go"]
    assert 3 in lines[0][1]
    assert lines == choice.candidate_lines(
        query, sources=index, texts=_FILES, expected_commit=_HEAD
    )
    for path, numbers in lines:
        assert 1 <= len(numbers) <= 3
        src = _FILES[path].splitlines()
        assert sum(len(src[n - 1].strip().encode()) for n in numbers) <= 124


@pytest.mark.parametrize(
    "test",
    [
        _test(lexical_rank=0),
        _test(vector_rank=True),
        _test(vector_rank=2),
        _test(via="vector"),
        _test(path="cost_test.go", symbol=f"/.billing::{_NAME}"),
        _test(path="other/fees_test.go", symbol=f"other.billing::{_NAME}"),
        _test(path="fees_test.py"),
        _test(tier="overlay"),
        _test(kind="other"),
        _test(name="SurchargeWithDiscount"),
        _test(name="TestSurcharge"),
        _test(name="TestPostalRate"),
        _test(symbol="/.billing::TestSurcharge"),
        _test(body="2\tfunc TestPostalRate(t *testing.T) {\n"),
    ],
)
def test_an_unconfirmed_test_cannot_replace_a_preview_hit(test: dict[str, Any]) -> None:
    index = _case(_FILES, query=_QUERY, linked=False).sources
    choice = _choice(test=test)
    lines = choice.candidate_lines(_QUERY, sources=index, texts=_FILES, expected_commit=_HEAD)
    assert _PATH not in dict(lines)


@pytest.mark.parametrize("path", list(_FILES))
def test_changed_source_cancels_the_comparison(path: str) -> None:
    index = _case(_FILES, query=_QUERY, linked=False).sources
    texts = _FILES | {path: _FILES[path] + "\n"}
    assert not _choice().candidate_lines(_QUERY, sources=index, texts=texts, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "changes",
    [
        {"lib/fees.go": _FILES[_PATH]},
        {"other.go": _FILES[_PATH]},
        {"manifest.go": _FILES[_PATH]},
        {_PATH: _FILES["manifest.go"]},
        {_PATH: _FILES[_PATH].replace("Discount", "Credit")},
        {_PATH: _FILES[_PATH].replace("Discount", "Credit") + "// discount\n"},
    ],
)
def test_active_competition_or_weak_evidence_keeps_the_original_hits(
    changes: dict[str, str],
) -> None:
    files = _FILES | changes
    index = _case(files, query=_QUERY, linked=False).sources
    choice = _choice(files=files)
    result = choice.candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert _PATH not in dict(result)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("Where", "Only check the preview. Where"),
        _QUERY.replace("surcharge", "surcharge in fees.go"),
        _QUERY.replace("discount", "discount test"),
        _QUERY.replace("discount", "discount documentation"),
        _QUERY.replace("priority", "priority in a single file"),
        _QUERY.replace("Where", "Please show the names only. Where"),
    ],
)
def test_explicit_instructions_block_test_guided_expansion(query: str) -> None:
    index = _case(_FILES, query=query, linked=False).sources
    choice = _choice(query=query)
    assert not choice.candidate_lines(query, sources=index, texts=_FILES, expected_commit=_HEAD)


def _python_lines(source: str) -> tuple[tuple[str, tuple[int, ...]], ...]:
    from tests.unit.test_sdk_file_handoffs import _catalog

    files = {
        "fees.py": source,
        "manifest.py": "def text():\n    return 'apply a surcharge'\n",
        "report.py": "def banner():\n    return 'discount takes priority'\n",
    }
    catalog = _catalog(files, links=()).with_sources(files, expected_commit=_HEAD)
    assert catalog
    rows = [
        _test(
            path="test_fees.py",
            symbol="test_fees::test_surcharge_and_discount",
            body="2\tdef test_surcharge_and_discount():\n3\t    assert rate(parcel)\n",
        )
    ]
    for n, p in enumerate(("manifest.py", "report.py"), 2):
        rows.append(
            _test(
                path=p,
                start_line=1,
                end_line=2,
                body=f"1\t{files[p].splitlines()[0]}\n",
                symbol="",
                vector_rank=n,
                lexical_rank=n - 1,
            )
        )
    choice = FileSelection(
        None,
        None,
        dict(as_of=dict(status="fresh", commit=_HEAD), retrieval_risk="low", results=rows),
        (),
        _namespace="code-parcel",
        _request=("main", _digest(_QUERY)),
    )
    return choice.candidate_lines(_QUERY, sources=catalog, texts=files, expected_commit=_HEAD)


def test_sibling_python_test_can_contribute_evidence_without_local_test_text() -> None:
    result = _python_lines(
        "def rate(item):\n    if item.surcharge:\n        return item.discount\n"
    )
    assert result[0] == ("fees.py", (2, 3))
    assert [p for p, _ in result[1:]] == ["manifest.py", "report.py"]


@pytest.mark.parametrize("mode", ["reordered", "tied", "misquoted", "stale", "scope"])
def test_a_mismatched_or_competing_preview_cannot_expand_the_candidates(mode: str) -> None:
    index = _case(_FILES, query=_QUERY, linked=False).sources
    choice = _choice()
    assert choice.preview
    rows = choice.preview["results"]
    if mode == "reordered":
        rows[0], rows[1] = rows[1], rows[0]
    elif mode == "tied":
        rows[1]["vector_rank"] = 1
    elif mode == "misquoted":
        rows[2]["body"] = rows[2]["body"].replace("priority", "payment")
    elif mode == "stale":
        choice.preview["as_of"]["status"] = "stale"
    else:
        rows[0]["namespace"] = "other"
    result = choice.candidate_lines(_QUERY, sources=index, texts=_FILES, expected_commit=_HEAD)
    assert _PATH not in dict(result)


@pytest.mark.parametrize("rivals", [1, 2])
def test_the_sibling_needs_one_of_the_two_strongest_code_passages(rivals: int) -> None:
    extra = """package billing
func calculate(item Item) int {
    if item.Checkout && item.HeavierAfterWrapping {
        return item.ApplySurcharge - item.Discount
    }
    return item.Priority
}
"""
    files = _FILES | {f"extra{i}.go": extra for i in range(rivals)}
    request = _case(files, query=_QUERY, linked=False)
    index = request.sources
    code = terms.ranked(index._passage_docs, (_QUERY,), _digest, code_only=True)
    assert code[rivals].path == _PATH
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert (_PATH in dict(result)) == (rivals == 1)


def test_an_action_on_an_oversized_line_cannot_borrow_words_from_a_comment() -> None:
    body = """package billing
func rate(item Item) int {
    if item.Surcharge > 0 { // Discount
        return item.Surcharge
    }
    return item.Discount // """
    files = _FILES | {_PATH: body + "x" * 128 + "\n}\n"}
    index = _case(files, query=_QUERY, linked=False).sources
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert _PATH not in dict(result)


@pytest.mark.parametrize(
    "source",
    [
        "from labels import surcharge, discount\ndef price(item):\n    return item.cost\n",
        "def price(item):\n    from labels import surcharge, discount\n    return item.cost\n",
        (
            "def price(item):\n"
            "    from labels import (\n        surcharge,\n        discount,\n    )\n"
            "    return item.cost\n"
        ),
        "def price(item):\n    import discount\n    return item.surcharge\n",
    ],
)
def test_imports_cannot_supply_the_words_of_an_action(source: str) -> None:
    assert not _python_lines(source)


def test_a_module_value_cannot_borrow_an_unrelated_return() -> None:
    source = (
        "package billing\n"
        "var text = Surcharge + Discount\n"
        "func rate(item Item) int {\n    return item.Cost\n}\n"
    )
    files = _FILES | {_PATH: source}
    index = _case(files, query=_QUERY, linked=False).sources
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert _PATH not in dict(result)


@pytest.mark.parametrize(
    "source",
    [
        "def price(surcharge, discount):\n    return 0\n",
        "def price(\n    surcharge,\n    discount,\n):\n    return 0\n",
        "def price(discount):\n    return item.surcharge\n",
        "def price(item):\n    return (lambda surcharge, discount: 0)(0, 0)\n",
        "def price(item):\n    return (lambda\n        surcharge, discount: 0)(0, 0)\n",
        "def price(item):\n    return (lambda discount: item.surcharge)(0)\n",
        "def price(item): return (lambda\n    surcharge, discount: 0)(0, 0)\n",
        "def price(item):\n    return [0 for surcharge, discount in item]\n",
    ],
)
def test_a_signature_alone_cannot_justify_an_action(source: str) -> None:
    assert not _python_lines(source)


def test_the_same_names_in_an_import_do_not_hide_the_real_operation() -> None:
    source = (
        "def price(item):\n"
        "    from labels import surcharge, discount\n"
        "    if item.surcharge:\n"
        "        return item.discount\n"
    )
    assert _python_lines(source)[0] == ("fees.py", (3, 4))


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("My package", "My express_pack package"),
        _QUERY.replace("My package", "My ExpressPack package"),
        _QUERY.replace(
            "My package is heavier after wrapping", "Our surcharge and discount both changed"
        ),
        _QUERY.replace(
            "Which discount takes priority", "If the discount changes, which alert fires"
        ),
        _QUERY.replace(
            "Which discount takes priority", "If the discount changes, which one takes precedence"
        ),
        _QUERY.replace(
            "Which discount takes priority", "If tax and discount apply, which one takes precedence"
        ),
        _QUERY.replace(
            "Which discount takes priority", "If tax and rebate apply, which one gets the discount"
        ),
    ],
)
def test_independent_actions_need_more_than_a_condition_or_report(query: str) -> None:
    index = _case(_FILES, query=query, linked=False).sources
    choice = _choice(query=query)
    result = choice.candidate_lines(query, sources=index, texts=_FILES, expected_commit=_HEAD)
    assert _PATH not in dict(result)


@pytest.mark.parametrize(
    "signature",
    [
        "func rate(surcharge, discount int) int {\n    return 0",
        "func rate(discount int) int {\n    return item.Surcharge",
        "func rate(\n    surcharge,\n    discount int,\n) int {\n    return 0",
        "func rate(item struct {\n    Surcharge, Discount int\n}) int {\n    return 0",
        "func rate(item Item) int {\n    type Fees struct { Surcharge, Discount int }\n    return 0",
        (
            "func rate(item Item) int {\n"
            "    type Fees interface { Rate(surcharge, discount int) int }\n"
            "    return 0"
        ),
        (
            "func rate(item int) struct {\n    Surcharge, Discount int\n} {\n"
            "    if item < 0 { panic(0) }\n    panic(1)"
        ),
        (
            "func rate(item int) int {\n"
            "    waived := func(surcharge, discount int) int { return 0 }\n"
            "    return waived(1, 2)"
        ),
        (
            "func rate(item int) int {\n"
            "    waived := func(\n        surcharge, discount int,\n    ) int { return 0 }\n"
            "    return waived(1, 2)"
        ),
    ],
)
def test_go_parameters_cannot_substitute_for_the_operation(signature: str) -> None:
    files = _FILES | {_PATH: "package billing\n" + signature + "\n}\n"}
    index = _case(files, query=_QUERY, linked=False).sources
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert _PATH not in dict(result)


def test_a_go_declaration_does_not_hide_matches_in_the_body() -> None:
    files = _FILES | {_PATH: _FILES[_PATH].replace("rate", "surchargeDiscount")}
    index = _case(files, query=_QUERY, linked=False).sources
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert result[0] == (_PATH, (3, 4, 6))


def test_a_go_method_with_a_complete_signature_can_supply_evidence() -> None:
    files = _FILES | {_PATH: _FILES[_PATH].replace("func rate", "func (s *Store) rate")}
    index = _case(files, query=_QUERY, linked=False).sources
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert result[0] == (_PATH, (3, 4, 6))


def test_a_lambda_in_another_function_does_not_hide_the_operation() -> None:
    source = (
        "def ignore():\n    return lambda a, b: 0\n"
        "def price(item):\n    if item.function and item.surcharge:\n        return item.discount\n"
    )
    assert _python_lines(source)[0] == ("fees.py", (4, 5))


@pytest.mark.parametrize(
    "nested",
    [
        "    def inner():\n        return item.discount",
        "    async def inner():\n        return item.discount",
        "    class Extra:\n        def inner(self):\n            return item.discount",
        "    if item.available:\n        def inner():\n            return item.discount",
    ],
)
def test_a_nested_python_scope_cannot_supply_an_action(nested: str) -> None:
    assert not _python_lines(f"def price(item):\n{nested}\n    return item.surcharge\n")


def test_a_quoted_lambda_is_not_a_closure() -> None:
    source = (
        "def price(item):\n    title = 'lambda'\n"
        "    if item.surcharge:\n        return item.discount\n"
    )
    assert _python_lines(source)[0] == ("fees.py", (3, 4))


def _with_end(index: SourceCatalog, name: str, end: int) -> SourceCatalog:
    owners = dict(index.catalog._owners)
    (row,) = owners[name]
    owners[name] = (replace(row, end=end),)
    return replace(index, catalog=replace(index.catalog, _owners=owners))


def _script_lines(
    body: str, *, suffix: str = "ts", stale: bool = False, end: int = 0
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    path = f"fees.{suffix}"
    files = {
        path: f"export function price(item) {{\n{body}\n}}\n",
        f"manifest.{suffix}": "export function text() {\n    return 'apply a surcharge'\n}\n",
        f"report.{suffix}": "export function title() {\n    return 'discount takes priority'\n}\n",
    }
    index = _case(files, query=_QUERY, linked=False, stale=path if stale else "").sources
    if end:
        index = _with_end(index, "price", end)
    choice = _choice(
        test=_test(
            path="fees.test.ts",
            symbol="fees.test::testSurchargeWithDiscount",
            start_line=1,
            end_line=3,
            body="1\texport function testSurchargeWithDiscount() {\n",
        )
    )
    assert choice.preview
    for row, p in zip(choice.preview["results"][1:], list(files)[1:], strict=True):
        row.update(path=p, start_line=1, end_line=3, body=f"1\t{files[p].splitlines()[0]}\n")
    return choice.candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "nested",
    [
        "    const helper = { rate(\n        surcharge, discount\n    ) { return 0 } };",
        "    class Helper { rate(surcharge, discount) { return 0 } }",
        "    const helper = { rate() { return item.surcharge + item.discount } };",
        "    const helper = (surcharge, discount) => 0;",
        "    interface Helper { rate(surcharge: number, discount: number): number }",
    ],
)
def test_a_nested_script_scope_cannot_supply_an_action(nested: str) -> None:
    assert not _script_lines(f"{nested}\n    return item.cost;")


@pytest.mark.parametrize(("suffix", "grammar"), [("ts", "typescript"), ("js", "javascript")])
def test_script_body_needs_matching_declaration_bounds(suffix: str, grammar: str) -> None:
    pytest.importorskip(f"tree_sitter_{grammar}")
    body = "    if (item.surcharge) {\n        return item.discount;\n    }"
    assert _script_lines(body, suffix=suffix)[0] == (f"fees.{suffix}", (2, 3))
    assert not _script_lines(body, suffix=suffix, stale=True)


def test_a_direct_python_method_can_supply_an_action() -> None:
    source = (
        "class Fees:\n    def price(self, item):\n        if item.surcharge:\n"
        "            return item.discount\n"
    )
    assert _python_lines(source)[0] == ("fees.py", (3, 4))


def test_an_invalid_script_cannot_contribute_lines() -> None:
    assert not _script_lines("    if (item.surcharge) {\n        return item.discount;\n    )")


def test_a_script_requires_its_grammar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    assert not _script_lines("    if (item.surcharge) {\n        return item.discount;\n    }")


def test_script_declarations_share_one_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("tree_sitter_typescript")
    parser = Mock(wraps=file_behaviors._parser(".ts"))
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: parser)
    text = "export function a() {\n    return 1;\n}\nexport function b() {\n    return 2;\n}\n"
    rows = {("a", 1, 3), ("b", 4, 6), ("other", 4, 6)}
    owners = file_test_preview._braced_owners("fees.ts", text, text.splitlines(), rows)
    assert owners == {("a", 1, 3), ("b", 4, 6)}
    parser.parse.assert_called_once_with(text.encode())


def test_go_requires_a_complete_unambiguous_body_without_a_grammar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    owners = file_test_preview._braced_owners
    lines = _FILES[_PATH].splitlines()
    rows = {("rate", 2, 7), ("wrong", 2, 7)}
    assert owners(_PATH, _FILES[_PATH], lines, rows) == {("rate", 2, 7)}
    for declaration in ("func rate(item struct {", "func rate(item int) interface {"):
        changed = [lines[0], declaration, *lines[2:]]
        assert not owners(_PATH, "\n".join(changed), changed, rows)
    for line in ("f := func(x int) int { return 0 }", "type Extra interface { rate(x int) }"):
        changed = [*lines[:2], line, *lines[3:]]
        assert not owners(_PATH, "\n".join(changed), changed, rows)


@pytest.mark.parametrize(("suffix", "grammar"), [("ts", "typescript"), ("js", "javascript")])
def test_a_closing_line_cannot_supply_evidence_from_the_next_declaration(
    suffix: str, grammar: str
) -> None:
    pytest.importorskip(f"tree_sitter_{grammar}")
    body = "    return item.cost;\n} const unrelated = (surcharge, discount) => {\n    return 0;"
    assert not _script_lines(body, suffix=suffix, end=3)
    supported = body.replace("return item.cost;", "return item.surcharge + item.discount;")
    assert _script_lines(supported, suffix=suffix, end=3)[0] == (f"fees.{suffix}", (2,))


@pytest.mark.parametrize(
    ("source", "stale_end"),
    [
        (
            "package billing\nfunc rate(item Item) int {\n    return item.Cost\n}\n"
            "var defaults = Fees{\n    Surcharge: 0, Discount: 0,\n}\n",
            7,
        ),
        (_FILES[_PATH], 5),
    ],
)
def test_go_without_a_grammar_requires_the_matching_closing_brace(
    monkeypatch: pytest.MonkeyPatch, source: str, stale_end: int
) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    files = _FILES | {_PATH: source}
    index = _case(files, query=_QUERY, linked=False).sources
    changed = _with_end(index, "rate", stale_end)
    assert not _choice().candidate_lines(
        _QUERY, sources=changed, texts=files, expected_commit=_HEAD
    )


@pytest.mark.parametrize("receiver", ["", "(s *Store) "])
def test_go_without_a_grammar_accepts_simple_grouped_results(
    monkeypatch: pytest.MonkeyPatch, receiver: str
) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    source = f"func {receiver}rate(item Item) (int, error) {{\n    return item.Cost, nil\n}}\n"
    rows = {("rate", 1, 3)}
    assert file_test_preview._braced_owners(_PATH, source, source.splitlines(), rows) == rows


def test_go_without_a_grammar_ignores_braces_in_comments_and_literals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    source = (
        "func rate(item Item) int {\n"
        "    show(\"quoted }\", '{') // func {\n"
        "    show(`raw\n}\n`) /* } struct */\n"
        "    if item.Surcharge > 0 {\n        return item.Discount\n    }\n    return 0\n}\n"
    )
    rows = {("rate", 1, 10)}
    assert file_test_preview._braced_owners(_PATH, source, source.splitlines(), rows) == rows


@pytest.mark.parametrize("suffix", ["tsx", "jsx"])
def test_paths_outside_the_passage_index_cannot_use_the_typescript_grammar(suffix: str) -> None:
    body = "    return item.surcharge + item.discount;"
    text = f"export function price(item) {{\n{body}\n}}\n"
    assert not _script_lines(body, suffix=suffix)
    assert not file_test_preview._braced_owners(
        f"fees.{suffix}", text, text.splitlines(), {("price", 1, 3)}
    )


@pytest.mark.parametrize("suffix", ["js", "mjs", "cjs"])
def test_a_javascript_body_can_contain_jsx(suffix: str) -> None:
    pytest.importorskip("tree_sitter_javascript")
    body = "    const value = <b>{item.surcharge + item.discount}</b>;\n    return value;"
    assert _script_lines(body, suffix=suffix)[0] == (f"fees.{suffix}", (2,))


@pytest.mark.parametrize(
    "value",
    [
        "func(surcharge, discount int) int { return 0 }",
        "struct { Surcharge, Discount, Cost int }{}",
    ],
)
def test_a_go_local_named_use_cannot_hide_a_nested_signature(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    call = "use(1, 2)" if value.startswith("func") else "use.Cost"
    body = (
        f"package billing\nfunc rate(item Item) int {{\n    use := {value}\n    return {call}\n}}\n"
    )
    files = _FILES | {_PATH: body}
    index = _case(files, query=_QUERY, linked=False).sources
    assert not _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)


def test_a_go_local_named_use_can_supply_an_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    body = (
        "package billing\nfunc rate(item Item) int {\n    use := item\n"
        "    return use.Surcharge + use.Discount\n}\n"
    )
    files = _FILES | {_PATH: body}
    index = _case(files, query=_QUERY, linked=False).sources
    result = _choice().candidate_lines(_QUERY, sources=index, texts=files, expected_commit=_HEAD)
    assert result[0] == (_PATH, (4,))


@pytest.mark.parametrize(
    "markup",
    ["surcharge discount", "surcharge {item.discount}", "surcharge\n        discount"],
)
def test_jsx_prose_cannot_supply_an_action(markup: str) -> None:
    pytest.importorskip("tree_sitter_javascript")
    body = f"    const value = <b>{markup}</b>;\n    return value;"
    assert not _script_lines(body, suffix="js")


def test_jsx_prose_does_not_hide_an_expression_on_the_same_line() -> None:
    pytest.importorskip("tree_sitter_javascript")
    body = "    const value = <b>見積金額 {item.surcharge + item.discount}</b>;\n    return value;"
    assert _script_lines(body, suffix="js")[0] == ("fees.js", (2,))


@pytest.mark.parametrize(
    "statement",
    [
        "const label = 'surcharge discount';",
        'const label = "Don\'t apply surcharge discount";',
        "const label = `Don't apply surcharge discount`;",
        "const label = `Don't apply surcharge ${item.discount}`;",
        "const label = /don't surcharge discount/i;",
        "// Don't apply a surcharge discount",
        "/* Don't apply a surcharge discount */",
        "/* Don't apply a surcharge\n        discount */",
    ],
)
def test_jsx_quotes_cannot_turn_literal_text_or_comments_into_actions(statement: str) -> None:
    pytest.importorskip("tree_sitter_javascript")
    returned = "notice" if statement.startswith("/") else "label"
    body = (
        "    if (!item) { return null; }\n    const notice = <b>Don't forget!</b>;\n"
        f"    {statement}\n    return {returned};"
    )
    assert not _script_lines(body, suffix="js")


@pytest.mark.parametrize(
    "value",
    [
        "`Don't apply ${item.surcharge + item.discount}`",
        "<b>Don't {item.surcharge + item.discount}</b>",
    ],
)
def test_jsx_quotes_keep_embedded_javascript_expressions(value: str) -> None:
    pytest.importorskip("tree_sitter_javascript")
    body = (
        "    if (!item) { return null; }\n    const notice = <b>Don't forget!</b>;\n"
        f"    const label = {value};\n    return label;"
    )
    assert _script_lines(body, suffix="js")[0] == ("fees.js", (4,))
