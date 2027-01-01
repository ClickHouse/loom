"""An option can affect two operations on the same instance."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_python_operations
from server.code.domain.units import CodeUnit
from server.settings import settings
from tests.unit.test_code_python_operations import _other, _type
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    "I use src.render([data, parts], sort_rows=True, compact_mode=None). "
    "In what order do the records appear? How does that affect the other rows?"
)


def _rows() -> list[CodeUnit]:
    owner, init, records, other = _type(
        "Writer",
        10,
        (
            "__init__",
            "(self, sort_rows=True, compact_mode=False):\n"
            "        self.sort_rows = sort_rows\n"
            "        self.compact_mode = compact_mode",
        ),
        (
            "records",
            "(self, data):\n"
            "        if self.sort_rows:\n"
            "            data.sort()\n"
            "        text = self.format_part(data)\n"
            "        if self.compact_mode is not None:\n"
            "            return text.strip()\n"
            "        return text",
        ),
        (
            "rows",
            "(self, parts):\n"
            "        text = self.format_part(parts)\n"
            "        if self.compact_mode:\n"
            "            return text.upper()\n"
            "        return text",
        ),
    )
    api = CodeUnit(
        unit_id="api",
        symbol="src.__init__::render",
        path="src/__init__.py",
        start_line=4,
        end_line=5,
        kind="function",
        via="both",
        body="def render(values, **options):\n    return write(values, **options)\n",
    )
    units = [records, api, *_other(2), init, *_other(6)[2:], owner, other]
    return [u.model_copy(update={"score": 1 / (i + 1)}) for i, u in enumerate(units)]


@pytest.mark.parametrize("decay", [0, 0.5])
@pytest.mark.parametrize("k", [1, 2, 4, 5, 9])
async def test_two_option_readers_survive_file_diversity(
    k: int, decay: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    rows, st = _rows(), _state()
    ordered = await _order(st, rows, _QUERY, k=k)
    assert [u.unit_id for u in ordered[:3]] == ["Writer.records", "api", "Writer.rows"]
    assert ordered[3].unit_id == "Writer.__init__"
    assert [u.unit_id for u in ordered] == [u.unit_id for u in st.result.pool]
    assert {u.unit_id for u in rows} == {u.unit_id for u in ordered}
    assert [u.score for u in rows] == [u.score for u in ordered]
    assert st.body_group == ("Writer.records", "Writer.rows")


def test_an_inline_call_keeps_the_same_fields() -> None:
    rows, st = _rows(), _state()
    q = _QUERY.replace("src.render", "`src.render").replace("None).", "None)`.")
    assert place_python_operations(st, rows, q, [])[2].unit_id == "Writer.rows"


@pytest.mark.parametrize("remaining", [[0], [10, 0]])
def test_no_selection_after_the_search_budget_expires(remaining: list[int]) -> None:
    rows, st = _rows(), _state()
    st.result.budget = Mock(partial=False, left_ms=Mock(side_effect=remaining))
    assert place_python_operations(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "before", ["I set src = alternate.", "I patch src.render = stub.", "I run import other as src."]
)
def test_a_replaced_public_function_is_not_the_anchor(before: str) -> None:
    rows, st = _rows(), _state()
    assert place_python_operations(st, rows, before + " " + _QUERY, []) is rows


@pytest.mark.parametrize("index", [0, -1])
def test_a_reader_must_not_reset_the_option(index: int) -> None:
    rows, st = _rows(), _state()
    rows[index].body = rows[index].body.replace(
        "text = self.format_part", "self.compact_mode = True\n        text = self.format_part"
    )
    rows[index].end_line += 1
    rows[-2].end_line += 1
    if index == 0:
        rows[-1].start_line += 1
        rows[-1].end_line += 1
    assert place_python_operations(st, rows, _QUERY, []) is rows


def test_another_public_function_with_the_same_spelling_is_ambiguous() -> None:
    rows, st = _rows(), _state()
    rows.append(
        rows[1].model_copy(
            update={
                "unit_id": "third",
                "path": "other/src/__init__.py",
                "symbol": "other.src.__init__::render",
            }
        )
    )
    assert place_python_operations(st, rows, _QUERY, []) is rows


@pytest.mark.parametrize("keyword", ["compact_mode=True", "sort_rows=False", "**defaults"])
def test_the_forwarded_settings_cannot_collide_with_another_argument(keyword: str) -> None:
    st, rows = _state(), _rows()
    rows[1].body = rows[1].body.replace("write(values, ", f"write(values, {keyword}, ")
    assert place_python_operations(st, rows, _QUERY, []) is rows


@pytest.mark.parametrize("field", ["compact_mode", "sort_rows", "unrelated"])
async def test_a_direct_helper_can_replace_the_supplied_setting(field: str) -> None:
    st, rows = _state(), _rows()
    owner = rows[-2]
    _, helper = _type(
        "Writer",
        owner.end_line,
        ("format_part", f"(self, v):\n        self.{field} = True\n        return str(v)"),
    )
    owner.body += helper.body.splitlines()[0] + "\n"
    owner.end_line = helper.end_line
    ordered = await _order(st, [*rows, helper], _QUERY)
    if field == "unrelated":
        assert ordered[2].unit_id == "Writer.rows"
        assert st.body_group == ("Writer.records", "Writer.rows")
    else:
        assert not st.body_group


@pytest.mark.parametrize(
    "q",
    [
        _QUERY.replace("src.", "other."),
        _QUERY.replace("render", "publish"),
        _QUERY.replace("sort_rows=True, ", ""),
        _QUERY.replace("compact_mode", "other"),
        _QUERY.replace("sort_rows", "compact_mode"),
        _QUERY.replace("compact_mode=None", "**options"),
        _QUERY.replace("sort_rows=True", "'sort_rows=True'"),
        _QUERY.replace("sort_rows=True", "sort_rows==True"),
        _QUERY.replace("[data, parts]", "wrap(data)"),
        _QUERY.split(" In what")[0] + " Where is this defined?",
        _QUERY.split(" In what")[0] + " What do the tests assert?",
        _QUERY + " Who calls this?",
        _QUERY + " Which other methods use this setting?",
        "I pass the string 'src.render(data, sort_rows=True, compact_mode=None)'. What happens?",
    ],
)
def test_only_explicit_options_of_the_named_call_are_evidence(q: str) -> None:
    rows, st = _rows(), _state()
    assert place_python_operations(st, rows, q, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "old,new",
    [
        ("if self.compact_mode:", "if self.other:"),
        ("if self.compact_mode:", "if 'self.compact_mode':"),
        ("if self.compact_mode:", "if other.compact_mode:"),
        ("if self.compact_mode:", "if self.compact_mode():"),
        ("self.format_part", "self.summarize"),
        ("self.compact_mode = compact_mode", "self.compact_mode = False"),
        ("self.sort_rows = sort_rows", "self.sort_rows = not sort_rows"),
        ("return write(values, **options)", "return write(values)"),
    ],
)
def test_the_same_owner_must_consume_the_supplied_setting(old: str, new: str) -> None:
    rows = _rows()
    for unit in rows:
        if unit.unit_id != "Writer.records":
            unit.body = unit.body.replace(old, new)
    st = _state()
    assert place_python_operations(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("i", [0, 1, 4, -1])
def test_a_second_definition_stops_the_group(i: int) -> None:
    st, rows = _state(), _rows()
    hidden = rows[i].model_copy(update={"unit_id": "again"})
    assert place_python_operations(st, rows, _QUERY, [hidden]) is rows
    assert not st.body_group
