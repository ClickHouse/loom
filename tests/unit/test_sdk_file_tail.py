"""Follow a formatting choice from a reported type to a loop over its own field."""

from __future__ import annotations

import pytest

from tests.unit.test_sdk_file_handoffs import _EDGE, _FILES, _NUMBER, _SWITCH, _check

_PAIR = (_FILES[0], _FILES[1])
_CHOICE = "Where does the formatter decide whether to remove trailing zeros"
_QUESTION = _CHOICE + ", and how does Number avoid removing every series component?"
_REPORT = "A service normalizes the number string 1.0.0 to 1. "


@pytest.mark.parametrize(
    "query",
    [
        _QUESTION,
        _REPORT + _QUESTION,
        "Our service converts the number value 0.0 into 0. " + _QUESTION,
        _CHOICE + " and how does Number keep at least one series part?",
    ],
)
def test_the_operand_and_the_preserved_field_identify_the_path(query: str) -> None:
    _check(_NUMBER, query, _PAIR, links=_EDGE)


@pytest.mark.parametrize(
    "query",
    [
        _REPORT.replace("number", "quantity") + _QUESTION,
        _REPORT.replace("to 1.", "to 0.") + _QUESTION,
        _REPORT.replace("1.0.0", "1.2.0") + _QUESTION,
        _REPORT.replace("1.0.0", "1.00") + _QUESTION,
        _QUESTION.replace("Number", "Amount"),
        _QUESTION.replace("series", "fraction"),
        _QUESTION.replace("every", "one"),
        _QUESTION.replace("avoid removing", "remove"),
        _QUESTION.replace("remove trailing", "keep trailing"),
        _QUESTION[:-1] + " and which test covers it?",
        "Read the docs. " + _QUESTION,
    ],
)
def test_unrelated_inputs_cannot_force_a_pair(query: str) -> None:
    _check(_NUMBER, query, (), links=_EDGE)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("if remove_padding", "if other"),
        ("data.shorten()", "other.shorten()"),
        ("from .packing", "from .other"),
        ("end > 1", "end > 0"),
        ("end -= 1", "end -= 2"),
        ("series[:end]", "series[1:]"),
        ("copy._series", "copy._other"),
    ],
)
def test_the_same_checked_loop_and_import_are_required(before: str, after: str) -> None:
    source = {path: text.replace(before, after) for path, text in _NUMBER.items()}
    assert source != _NUMBER
    _check(source, _REPORT + _QUESTION, (), links=_EDGE)


def test_missing_or_ambiguous_edges_cannot_bind_the_operand() -> None:
    _check(_NUMBER, _QUESTION, (), links=())
    _check(_NUMBER, _QUESTION, (), links=((0, 0, 1, 0),))
    another = _NUMBER[_FILES[0]].replace("format_number", "normalize")
    callers = {**_NUMBER, "lib/rival.py": another}
    for decoy in ("unrelated", "normalize", "format_number"):
        sources = {**callers, "lib/extra.py": f"def {decoy}(data): return data\n"}
        _check(sources, _QUESTION, (), links=(*_EDGE, (3, 0, 1, 1)))


def test_a_bare_name_must_be_unique_only_when_the_request_names_the_caller() -> None:
    sources = {**_NUMBER, "lib/extra.py": "def format_number(data): return data\n"}
    _check(sources, _QUESTION, _PAIR, links=_EDGE)
    _check(sources, _SWITCH, (), links=_EDGE)


@pytest.mark.parametrize(
    ("old", "new"), [("series", "loop"), ("Number", "Sloop"), ("service", "loop")]
)
def test_the_word_loop_does_not_change_the_question(old: str, new: str) -> None:
    sources = {p: t.replace(old, new) for p, t in _NUMBER.items()}
    query = (_REPORT + _QUESTION).replace(old, new).replace(old.lower(), new.lower())
    _check(sources, query, _PAIR, links=_EDGE)


@pytest.mark.parametrize("path", _PAIR)
@pytest.mark.parametrize(
    "write",
    [
        "Number._series = property(lambda s: (1, 0, 0), lambda s, v: None)",
        "setattr(Number, '_series', trap)",
    ],
)
def test_neither_module_can_replace_the_returned_field(path: str, write: str) -> None:
    sources = {**_NUMBER, path: _NUMBER[path] + write + "\n"}
    for query in (_REPORT + _QUESTION, _SWITCH):
        _check(sources, query, (), links=_EDGE)


def test_another_type_and_another_field_are_independent() -> None:
    source = {
        p: t.replace("Number", "Bill")
        .replace("series", "chunk")
        .replace("format_number", "compact")
        for p, t in _NUMBER.items()
    }
    query = (
        (_REPORT + _QUESTION)
        .replace("Number", "Bill")
        .replace("number", "bill")
        .replace("series", "chunk")
    )
    _check(source, query, _PAIR, links=_EDGE)


def test_an_instance_field_in_another_class_cannot_rule_out_a_caller() -> None:
    extra = "class Other:\n    def __init__(self): self._series = []\n"
    another = _NUMBER[_FILES[0]].replace("format_number", "normalize")
    sources = {**_NUMBER, _FILES[0]: _NUMBER[_FILES[0]] + extra}
    for query in (_REPORT + _QUESTION, _SWITCH):
        _check(sources, query, _PAIR, links=_EDGE)
    _check({**sources, "lib/rival.py": another}, _QUESTION, (), links=(*_EDGE, (3, 0, 1, 1)))
    _check(
        {**_NUMBER, "lib/rival.py": another + extra}, _QUESTION, (), links=(*_EDGE, (3, 0, 1, 1))
    )


def test_class_stores_inside_a_method_can_install_a_descriptor() -> None:
    extra = "    def __init__(self, text): Number._series = property(lambda s: (1,0,0), lambda s,v: None)\n"
    changed = {**_NUMBER, _FILES[1]: _NUMBER[_FILES[1]] + extra}
    _check(changed, _QUESTION, (), links=_EDGE)
