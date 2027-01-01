"""A Go call can update the object a later call reads."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_go_method_path import _fill, _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    "The catalog defines two groups. For a fresh log from pack.NewJournal(), "
    'what does catalog.Find(log, "red") return? What does log.SummaryText() return afterward?'
)
_READER = """func (j *Journal) SummaryText() string {
    if j == nil { return "" }
    text := strings.Join(j.names, ",")
    text = trimTags(text)
    return text
}"""
_CALLER = """func (c *Catalog) Find(journal *Journal, key string) bool {
    return c.db.lookup(journal, key)
}"""
_WRITER = """func (d *index) lookup(dst *Journal, key string) bool {
    dst.names = append(dst.names, key)
    return true
}"""


def _pool() -> list[CodeUnit]:
    return [
        _unit("Journal::SummaryText", _READER, 1),
        _unit("NewJournal", "func NewJournal() *Journal { return &Journal{} }", 10),
        _unit("Catalog::Find", _CALLER, 1, "catalog.go"),
        *_fill(),
        _unit("index::lookup", _WRITER, 1, "index.go"),
        _unit("Catalog", "type Catalog struct { db *index }", 10, "catalog.go"),
        _unit(
            "trimTags", "func trimTags(s string) string { return strings.Trim(s, string('#')) }", 12
        ),
    ]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        'log := pack.NewJournal(). After catalog.Find(log, "blue"), what does log.SummaryText() return?',
    ],
)
async def test_a_typed_write_and_the_reader_helper_fit_after_the_named_calls(query: str) -> None:
    rows = _pool()
    for depth in (1, 3, 5, len(rows)):
        state = _state()
        _pin(state, rows[1])
        placed = await _order(state, rows, query, k=depth)
        assert placed[:3] == rows[:3]
        assert [u.unit_id for u in placed[3:5]] == ["index::lookup", "trimTags"]
        assert [u.score for u in placed] == [u.score for u in rows]
        assert state.result.pool == placed
        assert state.body_group == ("Journal::SummaryText", "Catalog::Find")
    cards, _ = budget_units(placed[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [placed[0], cards[1], placed[2], *cards[3:]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        placed,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert state.result.units[0].body == _READER
    assert state.result.units[2].body == _CALLER
    assert state.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("pack.", "other."),
        _QUERY.replace("what does", "I set catalog.db = alternate. What does"),
        _QUERY.replace("what does", "I set catalog = alternate. What does"),
        _QUERY.replace("Find(log", "Find(another"),
        _QUERY.replace("log.SummaryText", "copy.SummaryText"),
        _QUERY.replace("afterward", "before the call"),
        _QUERY.replace("What does", "I reassign log = old. What does"),
        _QUERY.replace("What does", "I call log.Reset(). What does"),
        _QUERY.replace("afterward?", "afterward, and where is it defined?"),
        "Which tests use the following calls? " + _QUERY,
        "List all callers. " + _QUERY,
    ],
)
async def test_a_different_value_or_request_keeps_the_original_order(query: str) -> None:
    rows = _pool()
    assert await place_related(_state(), rows, query, []) is rows


@pytest.mark.parametrize(
    ("index", "old", "new"),
    [
        (0, "j.names", "j.errors"),
        (0, "text :=", "copy := j; copy.names = nil; text :="),
        (0, "text :=", 'audit(j.names); text := "" //'),
        (0, "trimTags(text)", "trimTags(unrelated)"),
        (0, "return text", "return j.fallback"),
        (0, "j.names", '[]string{"j.names"}'),
        (1, "*Journal", "*Other"),
        (2, "*Journal", "Journal"),
        (2, "journal, key", "other, key"),
        (2, "journal, key", "journal"),
        (2, "return", "alias := (journal); alias.names = nil; return"),
        (2, "return", "journal = replacement; return"),
        (2, "return", "c.db = other; return"),
        (2, "return", "alias := c; alias.db = other; return"),
        (2, "return", "journal.names = nil; return"),
        (-3, "*Journal", "*Other"),
        (-3, "dst.names =", "// dst.names ="),
        (-3, "dst.names =", "dst := elsewhere; dst.names ="),
        (-3, "dst.names =", "go func() { dst.names = nil }(); other ="),
        (-2, "db *index", "db Store"),
    ],
)
async def test_only_an_unambiguous_write_to_the_read_field_counts(
    index: int, old: str, new: str
) -> None:
    rows = _pool()
    rows[index].body = rows[index].body.replace(old, new)
    assert await place_related(_state(), rows, _QUERY, []) is rows


@pytest.mark.parametrize("index", [0, 1, 2, -3, -2])
async def test_a_hidden_competitor_or_split_body_prevents_placement(index: int) -> None:
    rows = _pool()
    duplicate = rows[index].model_copy(update={"unit_id": "extra"})
    assert await place_related(_state(), rows, _QUERY, [duplicate]) is rows
    rows[index].elided = True
    assert await place_related(_state(), rows, _QUERY, []) is rows


async def test_a_different_package_can_supply_the_same_public_method() -> None:
    rows = _pool()
    rival = rows[2].model_copy(
        update={"symbol": "alt.alt::Other::Find", "path": "alt/other.go", "unit_id": "other"}
    )
    assert await place_related(_state(), rows, _QUERY, [rival]) is rows


async def test_a_direct_read_needs_the_writer_and_no_unrelated_helper() -> None:
    rows = _pool()
    rows[0] = _unit(
        "Journal::SummaryText",
        "func (j *Journal) SummaryText() []string { audit(); return j.names }",
        1,
    )
    rows[-1] = _unit("audit", "func audit() {}", 20)
    rows[0], rows[2] = rows[2], rows[0]
    placed = await place_related(_state(), rows, _QUERY, [])
    assert [u.unit_id for u in placed[:5]] == [
        "Catalog::Find",
        "NewJournal",
        "Journal::SummaryText",
        "index::lookup",
        "item30",
    ]


@pytest.mark.parametrize(
    "steps",
    [
        'text := strings.Join(j.names, ","); audit(text); text, _ = loadSummary()',
        'text := "fallback"; if debug { text := strings.Join(j.names, ","); audit(text) }',
        'text := fallback; if debug { text := strings.Join(j.names, ","); audit(text) }',
        'if debug { text := strings.Join(j.names, ","); audit(text) }',
        'if text := strings.Join(j.names, ","); debug { audit(text) }',
        'text := strings.Join(j.names, ","); text, _ = loadSummary()',
        'text := strings.Join(j.names, ","); _, text = trimTags(text), fallback',
        'text := strings.Join(j.names, ","); _,\n    text = trimTags(text), fallback',
        'text := strings.Join(j.names, ","); ref := &text; *ref = fallback',
        'text := strings.Join(j.names, ","); replace(&text)',
        'text := strings.Join(j.names, ","); text=other',
        'text := strings.Join(j.names, ","); for _, text = range items { audit(text) }',
        'var text string; if debug { text := strings.Join(j.names, ","); audit(text) }',
    ],
)
async def test_a_shadowed_or_replaced_local_cannot_link_the_writer(steps: str) -> None:
    rows = _pool()
    rows[0] = _unit(
        "Journal::SummaryText",
        f"func (j *Journal) SummaryText() string {{\n    {steps}; return text\n}}",
        1,
    )
    state = _state()
    _pin(state, rows[1])
    assert await _order(state, rows, _QUERY) == rows
    assert not state.body_group


@pytest.mark.parametrize(
    "steps",
    [
        "alias := &dst.names; *alias = nil",
        "dst.names, _ = loadNames()",
        "_, dst.names = loadNames()",
        "dst.names = nil",
        "clear(dst.names)",
        "other.clear(dst.names)",
    ],
)
async def test_a_second_write_can_replace_the_observed_field(steps: str) -> None:
    rows = _pool()
    rows[-3].body = _WRITER.replace("return true", f"{steps}; return true")
    assert await place_related(_state(), rows, _QUERY, []) is rows


async def test_a_branch_can_transform_the_same_returned_local() -> None:
    rows = _pool()
    rows[0].body = _READER.replace(
        "text = trimTags(text)",
        'if text != "" { text = trimTags(text); text = strings.TrimSpace(text) }',
    )
    placed = await place_related(_state(), rows, _QUERY, [])
    assert [u.unit_id for u in placed[3:5]] == ["index::lookup", "trimTags"]


@pytest.mark.parametrize(
    ("unit", "steps"),
    [
        (2, "journal.Reset()"),
        (2, "journal.Entries.Reset()"),
        (2, "reset := journal.Reset; reset()"),
        (2, "c.clear(journal)"),
        (2, "other.Clear(journal)"),
        (2, "reset(journal)"),
        (-3, "dst.Reset()"),
        (-3, "reset := dst.Reset; reset()"),
        (-3, "d.clear(dst)"),
        (0, "j.Reset()"),
        (0, "reset := j.Reset; reset()"),
    ],
)
async def test_another_context_call_can_clear_the_write(unit: int, steps: str) -> None:
    rows = _pool()
    if unit == 2:
        rows[unit].body = _CALLER.replace(
            "return c.db.lookup(journal, key)",
            f"ok := c.db.lookup(journal, key); {steps}; return ok",
        )
    elif unit == 0:
        rows[unit].body = _READER.replace("text :=", f"{steps}; text :=")
    else:
        rows[unit].body = _WRITER.replace("return true", f"{steps}; return true")
    rows[3] = _unit("Journal::Reset", "func (j *Journal) Reset() { j.names = nil }", 20)
    rows.append(
        _unit("Catalog::clear", "func (c *Catalog) clear(p *Journal) { p.names = nil }", 110)
    )
    state = _state()
    _pin(state, rows[1])
    assert await _order(state, rows, _QUERY) == rows
    assert not state.body_group


@pytest.mark.parametrize(
    ("expression", "last"),
    [
        ('strings.Join(j.names, ",")', "item30"),
        ("formatNames(j.names)", "formatNames"),
    ],
)
async def test_a_fallback_helper_does_not_compute_the_observed_field(
    expression: str, last: str
) -> None:
    rows = _pool()
    rows[0] = _unit(
        "Journal::SummaryText",
        "func (j *Journal) SummaryText() string { "
        f"if j == nil {{ return defaultText() }}; return {expression} }}",
        1,
    )
    rows.append(_unit("defaultText", 'func defaultText() string { return "" }', 20))
    rows.append(_unit("formatNames", "func formatNames(v []string) string { return v[0] }", 21))
    placed = await place_related(_state(), rows, _QUERY, [])
    assert [u.unit_id for u in placed[3:5]] == ["index::lookup", last]


@pytest.mark.parametrize(
    ("change", "related"),
    [
        ("", True),
        ("entry = replacement", False),
        ("entry.child = replacement", False),
        ("other.Find(journal, key)", False),
        ("c.clear(journal)", False),
    ],
)
async def test_only_the_delegated_result_can_continue_the_operation(
    change: str, related: bool
) -> None:
    rows = _pool()
    extra = f"{change}; " if change else ""
    rows[2].body = _CALLER.replace(
        "return c.db.lookup(journal, key)",
        f"entry := c.db.lookup(journal, key); {extra}journal.Key = c.next(journal); "
        "return entry.child.Find(journal, journal.Key)",
    )
    rows[-3].body = _WRITER.replace("bool", "*record").replace("return true", "return d.item")
    rows.extend(
        [
            _unit("Journal", "type Journal struct {\n    Key string\n    names []string\n}", 20),
            _unit(
                "Catalog::next", "func (c *Catalog) next(p *Journal) string { return p.Key }", 50
            ),
            _unit("Catalog::clear", "func (c *Catalog) clear(p *Journal) { p.names = nil }", 51),
        ]
    )
    placed = await place_related(_state(), rows, _QUERY, [])
    assert (placed[3].unit_id == "index::lookup") is related
