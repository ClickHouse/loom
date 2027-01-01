"""A default callback can connect one open struct preview to an error branch."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import from_files
from loom.file_selection import FileSelection, LinkedPair
from loom.file_sources import SourceCatalog

from server.code.domain.extract.lang_go import parse_go

pytestmark = pytest.mark.asyncio
_HEAD = "c" * 40
_QUERY = (
    "An expired pass fails for visitors but works for members. "
    "When does the gate use the default pass check? "
    "Why does that check treat the two cases differently?"
)
_CALLER = """package venue

// Gate controls admission.
type Gate struct {
    Pass PassRule
    Member bool
}

func (g *Gate) Admit(days int) error {
    if g.Pass == nil {
        return inspect(g, days)
    }
    return g.Pass(g, days)
}
"""
_TARGET = """package venue

import "fmt"

type PassRule func(g *Gate, days int) error

func inspect(g *Gate, days int) error {
    if !g.Member && days < 0 {
        return fmt.Errorf("expired pass")
    }
    return nil
}
"""
_FILES = {"entry.go": _CALLER, "rules.go": _TARGET}
_PAIR = LinkedPair("entry.go", "rules.go", "indexed_call")


def _catalog(
    files: dict[str, str], *, links: bool = True, stale: str = "", rival: int = 0
) -> SourceCatalog:
    rows: list[dict[str, Any]] = []
    for path, text in files.items():
        decls = [
            dict(
                name=d.name,
                qualified_name=d.qualified_name,
                kind=d.kind,
                tier="treesitter",
                start_line=d.start_line,
                end_line=d.end_line + (d.name == stale),
            )
            for d in parse_go(path, text.encode()).symbols
            if d.kind in ("function", "type", "struct")
        ]
        rows.append(
            dict(
                path=path,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                indexed_commit=_HEAD,
                declarations=decls,
                links=[],
            )
        )
    if links:
        rows[0]["links"].append([1, 1, 1, "calls"])
    if rival:
        rows[0]["links"].append([2, 1, rival, "calls"])
    reply = dict(
        files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
    )
    cat = from_files("org", "code-entry", reply, include_links=True)
    assert cat
    src = cat.with_sources(files, expected_commit=_HEAD)
    assert src
    return src


async def _selection(query: str, *, tests: bool = True, **changes: Any) -> FileSelection:
    opening = dict(
        path="entry.go",
        symbol="",
        kind="other",
        start_line=3,
        end_line=7,
        body="3\t// Gate controls admission.\n4\ttype Gate struct {\n",
        granularity="preview",
        elided=False,
        via="both",
        next=f"code.read expected_commit={_HEAD}",
    )
    opening.update(changes)
    preview = dict(
        results=[dict(opening, path="entry_test.go"), opening] if tests else [opening],
        as_of=dict(status="fresh", commit=_HEAD),
        retrieval_risk="low",
    )
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    choice = await CodeClient(agent).file_selection(query, namespace="code-entry")
    agent.transport.post.assert_awaited_once()
    assert choice.path is None and not choice.shortlist
    return choice


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "An expired pass works for members while visitors are rejected. "
        "How is the gate's fallback pass validator selected, and why does it reject one but accept the other?",
    ],
)
async def test_inspection_follows_the_default_check_without_choosing_a_file(query: str) -> None:
    choice, src = await _selection(query), _catalog(_FILES)
    assert choice.linked_pair(query, sources=src, expected_commit=_HEAD) is None
    assert choice.inspect_preview(query, sources=src, texts=_FILES, expected_commit=_HEAD) == (
        _PAIR,
        (),
    )
    assert choice.candidate_lines(query, sources=src, texts=_FILES, expected_commit=_HEAD) == ()
    assert choice.path is None and not choice.shortlist


async def test_a_different_instance_must_be_both_passed_and_returned() -> None:
    query = (
        "An oversize parcel is rejected for economy but accepted on express. "
        "Where is the fallback size validator applied for a parcel, "
        "and how does it distinguish economy from express?"
    )
    files = {
        "parcel.go": """package shipping

type Parcel struct {
    Size SizeRule
    Express bool
    Economy bool
}

func (p *Parcel) Route(next *Parcel, weight int) (*Parcel, error) {
    if next.Size == nil {
        return next, weigh(next, weight)
    }
    return next, nil
}
""",
        "limits.go": """package shipping

import "errors"

type SizeRule func(*Parcel, int) error

func weigh(order *Parcel, weight int) error {
    if order.Express {
        return nil
    }
    if order.Economy && weight > 20 {
        return errors.New("oversize parcel")
    }
    return nil
}
""",
    }
    choice = await _selection(
        query, tests=False, path="parcel.go", body="3\ttype Parcel struct {\n"
    )
    src = _catalog(files)
    assert choice.linked_pair(query, sources=src, expected_commit=_HEAD) is None
    assert choice.inspect_preview(query, sources=src, texts=files, expected_commit=_HEAD) == (
        LinkedPair("parcel.go", "limits.go", "indexed_call"),
        (),
    )
    for before, after in (
        ("weigh(next, weight)", "weigh(next, 0)"),
        ("if next.Size == nil", "next = nil\n    if next.Size == nil"),
    ):
        changed = files | {"parcel.go": files["parcel.go"].replace(before, after)}
        assert not choice.inspect_preview(
            query, sources=_catalog(changed), texts=changed, expected_commit=_HEAD
        )[0]
    for wrong in ("p, weigh(next", "next, weigh(p"):
        changed = files | {"parcel.go": files["parcel.go"].replace("next, weigh(next", wrong)}
        assert not choice.inspect_preview(
            query, sources=_catalog(changed), texts=changed, expected_commit=_HEAD
        )[0]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Pass PassRule", "Pass OtherRule"),
        ("PassRule func", "PassRule = func"),
        ("PassRule func(g ", "PassRule func(g, h "),
        ("PassRule func(g *Gate, days int)", "PassRule func(g *Gate, days ...int)"),
        ("inspect(g *Gate, days int)", "inspect(g *Gate, days ...int)"),
        ("inspect(g *Gate,", "inspect(g, h *Gate,"),
        ("inspect(g, days)", "inspect(g, days...)"),
        ("days int) error\n", "days string) error\n"),
        ("if g.Pass == nil", "if g.Pass != nil"),
        ("(g, days)", "(g, 0)"),
        ("if g.Pass == nil", "g = nil\n    if g.Pass == nil"),
        ("if g.Pass == nil", "days = 0\n    if g.Pass == nil"),
        ("if g.Pass == nil", "g = other\n    if g.Pass == nil"),
        (
            "if g.Pass == nil",
            "g.Pass = func(g *Gate, d int) error {return nil}\n    if g.Pass == nil",
        ),
        (
            "if g.Pass == nil",
            "g = &Gate{Pass: func(g *Gate, d int) error {return nil}}\n    if g.Pass == nil",
        ),
        (
            "if g.Pass == nil",
            "*g = Gate{func(g *Gate, d int) error {return nil}, false}\n    if g.Pass == nil",
        ),
        ("if g.Pass == nil", "if g.Other == nil"),
        ("if g.Pass == nil", "inspect := alternate\n    if g.Pass == nil"),
        ("return inspect(g, days)", "return inspect(other, days)"),
        ("return inspect(g, days)", "return nil // return inspect(g, days)"),
        ("return inspect(g, days)", "inspect(g, days); return nil"),
        ("!g.Member", "!another.Member"),
        ("Member", "Disabled"),
        ("!g.Member", "false && !g.Member"),
        ('return fmt.Errorf("expired pass")', 'return nil // fmt.Errorf("expired pass")'),
        ("expired pass", "invalid pass"),
        ("expired pass", "expired card"),
        ('import "fmt"', 'import "C"\nimport "fmt"'),
        ("package venue", "//go:build linux\n\npackage venue"),
    ],
)
async def test_matching_words_cannot_replace_the_call_and_the_error(
    before: str, after: str
) -> None:
    files = {path: text.replace(before, after) for path, text in _FILES.items()}
    assert files != _FILES
    choice = await _selection(_QUERY)
    assert not choice.inspect_preview(
        _QUERY, sources=_catalog(files), texts=files, expected_commit=_HEAD
    )[0]


@pytest.mark.parametrize("stale", ["Gate", "Admit", "PassRule", "inspect", ""])
async def test_requires_the_directed_link_and_all_four_indexed_spans(stale: str) -> None:
    choice = await _selection(_QUERY)
    src = _catalog(_FILES, stale=stale, links=bool(stale))
    assert not choice.inspect_preview(_QUERY, sources=src, texts=_FILES, expected_commit=_HEAD)[0]


async def test_a_second_method_can_share_the_type_but_not_the_failure() -> None:
    choice = await _selection(_QUERY)
    extra = _CALLER[_CALLER.index("func ") :].replace("Admit", "Verify")
    alternate = _TARGET[_TARGET.index("func inspect") :].replace("inspect", "validate")
    files = {
        "entry.go": _CALLER + extra.replace("inspect", "validate"),
        "rules.go": _TARGET + alternate,
    }
    for call, target, index, expected in (
        (_CALLER + extra, _TARGET, 1, None),
        (files["entry.go"], files["rules.go"], 2, None),
        (files["entry.go"], files["rules.go"], 0, None),
        (
            files["entry.go"],
            _TARGET + "func validate(g *Gate, days int) error { return nil }\n",
            2,
            _PAIR,
        ),
    ):
        checked = {"entry.go": call, "rules.go": target}
        assert (
            choice.inspect_preview(
                _QUERY, sources=_catalog(checked, rival=index), texts=checked, expected_commit=_HEAD
            )[0]
            == expected
        )


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("default", "custom"),
        _QUERY.replace("pass check", "password check"),
        _QUERY.replace("expired pass", "missing pass"),
        _QUERY.replace("that check", "a different callback"),
        _QUERY.replace("the two cases", "these payment currencies"),
        _QUERY.replace("treat the two cases differently", "write the visitor log"),
        _QUERY.replace("Why does", "Which single file explains why"),
    ],
)
async def test_unrelated_or_restricted_questions_stay_open(query: str) -> None:
    choice = await _selection(query)
    assert not choice.inspect_preview(
        query, sources=_catalog(_FILES), texts=_FILES, expected_commit=_HEAD
    )[0]


async def test_both_texts_and_the_struct_opening_must_be_current() -> None:
    src = _catalog(_FILES)
    choice = await _selection(_QUERY)
    for path, text in _FILES.items():
        stale = _FILES | {path: text + "// changed\n"}
        assert not choice.inspect_preview(_QUERY, sources=src, texts=stale, expected_commit=_HEAD)[
            0
        ]
    for changes in (
        dict(symbol="/.venue::Another"),
        dict(body="3\t// previous version\n"),
        dict(end_line=4),
        dict(tier="overlay"),
    ):
        shown = await _selection(_QUERY, **changes)
        assert not shown.inspect_preview(_QUERY, sources=src, texts=_FILES, expected_commit=_HEAD)[
            0
        ]


async def test_no_platform_specific_target_or_missing_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    choice = await _selection(_QUERY)
    platform = {"entry.go": _CALLER, "rules_windows.go": _TARGET}
    assert not choice.inspect_preview(
        _QUERY, sources=_catalog(platform), texts=platform, expected_commit=_HEAD
    )[0]
    src = _catalog(_FILES)
    monkeypatch.setattr("loom.file_options._parser", lambda: None)
    assert not choice.inspect_preview(_QUERY, sources=src, texts=_FILES, expected_commit=_HEAD)[0]


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ("// Gate controls admission.", _PAIR),
        ("// Gateway controls admission.", None),
        ("// About the other thing.", None),
    ],
)
async def test_comment_must_identify_the_verified_struct(
    doc: str, expected: LinkedPair | None
) -> None:
    files = _FILES | {"entry.go": _CALLER.replace("// Gate controls admission.", doc)}
    choice = await _selection(_QUERY, body=f"3\t{doc}\n")
    assert (
        choice.inspect_preview(_QUERY, sources=_catalog(files), texts=files, expected_commit=_HEAD)[
            0
        ]
        == expected
    )


async def test_stale_caller_cannot_remove_a_matching_alternative() -> None:
    extra = (
        _CALLER[_CALLER.index("func ") :].replace("Admit", "Verify").replace("inspect", "validate")
    )
    alternate = _TARGET[_TARGET.index("func inspect") :].replace("inspect", "validate")
    files = {"entry.go": _CALLER + extra, "rules.go": _TARGET + alternate}
    choice = await _selection(_QUERY)
    assert not choice.inspect_preview(
        _QUERY, sources=_catalog(files, stale="Verify"), texts=files, expected_commit=_HEAD
    )[0]


@pytest.mark.parametrize("subject", ["Car", "Cars"])
async def test_short_name_is_not_a_prefix_of_an_arbitrary_subject(subject: str) -> None:
    query = _QUERY.replace("pass", "card")
    files = {
        "entry.go": _CALLER.replace("Pass", subject),
        "rules.go": _TARGET.replace("PassRule", subject + "Rule").replace(
            "expired pass", "expired gate"
        ),
    }
    choice = await _selection(query)
    assert not choice.inspect_preview(
        query, sources=_catalog(files), texts=files, expected_commit=_HEAD
    )[0]


@pytest.mark.parametrize(
    "condition", ["nil == g.Pass", "g.Pass==nil", "(g.Pass) == nil", "(g.Pass == nil)"]
)
async def test_an_alternative_spelling_cannot_hide_a_competing_method(condition: str) -> None:
    extra = (
        _CALLER[_CALLER.index("func ") :].replace("Admit", "Verify").replace("inspect", "validate")
    )
    alternate = _TARGET[_TARGET.index("func inspect") :].replace("inspect", "validate")
    files = {
        "entry.go": _CALLER + extra.replace("g.Pass == nil", condition),
        "rules.go": _TARGET + alternate,
    }
    choice = await _selection(_QUERY)
    assert not choice.inspect_preview(
        _QUERY, sources=_catalog(files, rival=2), texts=files, expected_commit=_HEAD
    )[0]


@pytest.mark.parametrize("guard", ["nil == (g.Pass)", "(g.Pass==nil)"])
async def test_nil_check_compares_the_same_selector_in_either_order(guard: str) -> None:
    files = _FILES | {"entry.go": _CALLER.replace("g.Pass == nil", guard)}
    choice = await _selection(_QUERY)
    assert (
        choice.inspect_preview(_QUERY, sources=_catalog(files), texts=files, expected_commit=_HEAD)[
            0
        ]
        == _PAIR
    )


async def test_an_independent_function_call_with_the_same_field_name_is_not_a_guard() -> None:
    caller = (
        _CALLER
        + """
type Ticket struct {}
func (t *Ticket) Pass() bool {return true}

func (g *Gate) Book(t *Ticket) bool {
    return t.Pass()
}
"""
    )
    files = _FILES | {"entry.go": caller}
    choice = await _selection(_QUERY)
    assert (
        choice.inspect_preview(_QUERY, sources=_catalog(files), texts=files, expected_commit=_HEAD)[
            0
        ]
        == _PAIR
    )


@pytest.mark.parametrize(
    "guard",
    [
        "if p := g.Pass; p == nil",
        "p := g.Pass; if p == nil",
        "var p = (g.Pass); if nil == p",
        "p := g.Pass; if p != nil",
    ],
)
async def test_competing_method_cannot_hide_the_field_behind_an_alias(guard: str) -> None:
    extra = (
        _CALLER[_CALLER.index("func ") :].replace("Admit", "Verify").replace("inspect", "validate")
    )
    alternate = _TARGET[_TARGET.index("func inspect") :].replace("inspect", "validate")
    files = {
        "entry.go": _CALLER + extra.replace("if g.Pass == nil", guard),
        "rules.go": _TARGET + alternate,
    }
    choice = await _selection(_QUERY)
    assert not choice.inspect_preview(
        _QUERY, sources=_catalog(files, rival=2), texts=files, expected_commit=_HEAD
    )[0]


@pytest.mark.parametrize(
    ("kind", "condition"),
    [
        ("uint", "days < 0"),
        ("[]string", "len(days) < 0"),
        ("[4]int", "len(days) > 4"),
        ("[]byte", "len(days) < 00"),
    ],
)
async def test_impossible_input_bound_is_not_diagnostic_evidence(kind: str, condition: str) -> None:
    files = {
        p: s.replace("days int", "days " + kind).replace("days < 0", condition)
        for p, s in _FILES.items()
    }
    choice = await _selection(_QUERY)
    assert not choice.inspect_preview(
        _QUERY, sources=_catalog(files), texts=files, expected_commit=_HEAD
    )[0]


@pytest.mark.parametrize("expr", ["len(days) > 0", "len(days) == 0"])
async def test_possible_slice_lengths_can_explain_a_failure(expr: str) -> None:
    files = {
        p: s.replace("days int", "days []string").replace("days < 0", expr)
        for p, s in _FILES.items()
    }
    choice = await _selection(_QUERY)
    assert (
        choice.inspect_preview(_QUERY, sources=_catalog(files), texts=files, expected_commit=_HEAD)[
            0
        ]
        == _PAIR
    )
