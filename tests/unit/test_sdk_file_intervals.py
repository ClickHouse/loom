"""Link a named check to the two limits for the requested variant."""

from __future__ import annotations

import ast
from unittest.mock import Mock

import pytest
from loom.file_catalog import from_files
from loom.file_intervals import interval_sites

from tests.unit.test_sdk_file_handoffs import _REV, _catalog
from tests.unit.test_sdk_file_validators import _SHA, _file

_PATH = "lib/editions.py"
_QUERY = "Which check in list_editions restricts support for Copper to versions 4.6 and 4.7?"
_SOURCE = """\
def list_editions(release, variant):
    if variant == 'tin':
        if release < (4, 6):
            return []
    elif variant == 'copper':
        if release > (4, 7) or release < (4, 6):
            return []
    return [variant]
"""


def _check(
    expected=(), *, question=_QUERY, text=_SOURCE, rival="def prepare(): pass\n", reads=None
):
    files = {_PATH: text, "lib/extra.py": rival}
    catalog = _catalog(files, links=())
    assert not catalog.shortlist(question, expected_commit=_REV)
    read = Mock(return_value=files)
    for client in (
        catalog.with_sources(files, expected_commit=_REV),
        catalog.defer_sources(read, expected_commit=_REV),
    ):
        assert client
        assert not client.shortlist(question, expected_commit="b" * 40)
        assert client.shortlist(question, expected_commit=_REV) == expected
    if reads is not None:
        assert read.call_count == reads


def test_both_tuple_limits_guard_the_same_variant():
    _check((_PATH,), reads=1)
    _check(
        (_PATH,),
        text=_SOURCE.replace(
            "release > (4, 7) or release < (4, 6)", "release < (4, 6) or release > (4, 7)"
        ),
    )
    question = "What condition in edge_formats limits 32-bit DataBus to EdgeOS 4.6 through 4.7?"
    text = _SOURCE.replace("list_editions", "edge_formats").replace("copper", "db32")
    _check((_PATH,), text=text, question=question)
    for a, b in (("32-bit", "64-bit"), ("EdgeOS", "OtherOS"), ("DataBus", "PacketBus")):
        _check(text=text, question=question.replace(a, b))


@pytest.mark.parametrize(
    "old,new",
    [
        ("'copper'", "'lead'"),
        ("'tin'", "'COPPER'"),
        ("== 'copper'", "!= 'copper'"),
        ("release >", "other >"),
        ("release >", "release >="),
        ("release <", "release <="),
        ("or release", "and release"),
        ("(4, 7)", "(4, 8)"),
        ("release > (4, 7) or ", ""),
        ("return []", "return [variant]"),
        ("def list_editions", "@decorate\ndef list_editions"),
        ("if variant", "release = other\n    if variant"),
        ("if variant", "return []\n    if variant"),
        ("elif variant == 'copper'", "elif variant == 'tin'"),
        ("if release >", "if disabled:\n            return []\n        if release >"),
    ],
)
def test_one_sided_conflicting_and_unreachable_checks_do_not_count(old, new):
    _check(text=_SOURCE.replace(old, new, 1 if old == "if variant" else -1))


@pytest.mark.parametrize(
    "old,new",
    [
        ("Copper", "Iron"),
        ("4.6", "4.5"),
        ("4.7", "4.8"),
        ("4.7", "4.6"),
        ("restricts", "extends"),
        ("check", "test"),
        ("list_editions", "read_editions"),
        ("4.6 and 4.7", "4.7 and 4.6"),
        ("4.7?", "4.7 and where is this called?"),
    ],
)
def test_identifier_role_variant_and_bounds_must_agree(old, new):
    _check(question=_QUERY.replace(old, new))


def test_duplicate_declarations_abstain():
    _check(rival=_SOURCE, reads=0)
    _check(text=_SOURCE + "\nlist_editions=other\n")


@pytest.mark.parametrize("code", ["DB2", "DB_X", "DB_"])
def test_an_architecture_code_keeps_its_digits_and_separators(code):
    question = _QUERY.replace("Copper", "32-bit " + code)
    target = code.lower() + "32"
    abbreviated = "".join(c for c in code if c.isupper()).lower() + "32"
    _check(question=question, text=_SOURCE.replace("tin", target).replace("copper", abbreviated))
    _check((_PATH,), question=question, text=_SOURCE.replace("copper", target))


_BAND = """\
class Band:
    def __init__(self, low=None, high=None, *, low_inclusive=True, high_inclusive=True):
        self.low = low
        self.high = high
        self.low_inclusive = low_inclusive
        self.high_inclusive = high_inclusive
        self.label = "closed" if self.high_inclusive else "open"

    def __call__(self, reading):
        if self.low is not None and (
            reading < self.low if self.low_inclusive else reading <= self.low
        ):
            raise ValueError(reading)
        if self.high is not None and (
            reading > self.high if self.high_inclusive else reading >= self.high
        ):
            note = self.label
            raise ValueError(note)
        return reading
"""
_BOUND = (
    "Show me the comparison in Band that rules out a measurement "
    "right on the upper boundary when high_inclusive is false."
)
_REPORT = (
    "A measurement equal to the upper limit fails a Band check when I set high_inclusive to false. "
    "Where is the comparison that rejects equality?"
)
_REFERENCE = (
    "With low_inclusive set to true, Band accepts a sample right at the minimum. "
    "Which guard allows a sample equal to that limit?"
)
_BOUNDS = "lib/limits.py"


def _bound_catalog(text, rival, stale=""):
    sources = {_BOUNDS: text, "lib/spare.py": rival or _BAND.replace("Band", "Spare")}
    files = [_file(p, s) for p, s in sources.items()]
    if stale:
        row = next(d for d in files[0]["declarations"] if d["name"] == stale)
        row["end_line"] -= 1
    catalog = from_files(
        "org",
        "code-meter",
        dict(files=files, total=2, truncated=False, as_of={"commit": _SHA, "status": "fresh"}),
    )
    assert catalog
    return catalog, sources


def _boundary(expected=(), *, query=_BOUND, text=_BAND, rival="", stale="", reads=None):
    catalog, sources = _bound_catalog(text, rival, stale)
    assert not catalog.shortlist(query, expected_commit=_SHA)
    read = Mock(return_value=sources)
    for client in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(read, expected_commit=_SHA),
    ):
        assert client
        assert not client.shortlist(query, expected_commit="c" * 40)
        assert client.shortlist(query, expected_commit=_SHA) == expected
    if reads is not None:
        assert bool(catalog.source_paths_for(query, expected_commit=_SHA)) == bool(reads)
        assert read.call_count == reads


@pytest.mark.parametrize(
    "query",
    [
        _BOUND,
        "With high_inclusive set to false, which comparison in Band rejects a value at the upper limit?",
        "If low_inclusive is True, which guard in Band accepts a value at the lower limit?",
        "Which check in Band rejects a reading at the lower bound if low_inclusive is False?",
        "What comparison in Band allows a value equal to the upper limit with high_inclusive=True?",
        "Please find the guard in Band that accepts a value on the lower boundary when low_inclusive is true.",
        _REPORT,
        _REFERENCE,
        "An input on the lower endpoint passes the Band validator if low_inclusive=True. "
        "Please show the condition that includes equality.",
        "Band excludes a reading exactly at the maximum with high_inclusive set to false. "
        "What comparison rules out a reading at that boundary?",
    ],
)
def test_equality_at_either_end_depends_on_the_named_option(query):
    _boundary((_BOUNDS,), query=query, reads=1)


def test_an_exclusive_flag_reverses_the_two_arms_of_the_comparison():
    text = (
        _BAND.replace("Band", "LevelCheck")
        .replace("high", "maximum")
        .replace("maximum_inclusive", "maximum_exclusive")
        .replace(
            "reading > self.maximum if self.maximum_exclusive else reading >= self.maximum",
            "reading >= self.maximum if self.maximum_exclusive else reading > self.maximum",
        )
    )
    query = "Which condition in LevelCheck excludes a sample at the upper bound if maximum_exclusive is true?"
    _boundary((_BOUNDS,), text=text, query=query, reads=1)
    _boundary(text=text, query=query.replace("true", "false"), reads=0)
    report = (
        "If maximum_exclusive is False, LevelCheck allows a value on the upper bound. "
        "Find the check that accepts equality."
    )
    _boundary((_BOUNDS,), text=text, query=report, reads=1)
    _boundary(text=text, query=report.replace("False", "True"), reads=0)


@pytest.mark.parametrize(
    "query",
    [
        _REPORT.replace("fails", "passes"),
        _REPORT.replace("rejects", "allows"),
        _REPORT.replace("false", "true").replace("rejects", "accepts"),
        _REPORT.replace("upper", "lower"),
        _REPORT.replace("equal to", "above"),
        _REPORT.replace("high_inclusive", "low_inclusive"),
        _REPORT.replace("Band", "Missing"),
        _REPORT.replace("comparison", "test"),
        _REPORT.replace("fails", "never fails"),
        _REPORT.replace("equality", "inequality"),
        _REPORT.replace("equality", "equality and where is it called"),
        _REPORT.replace("false.", "false?"),
        _REPORT + " Which file calls it?",
        _REFERENCE.replace("accepts", "rejects"),
        _REFERENCE.replace("a sample equal", "a reading equal"),
        _REFERENCE.replace("minimum", "maximum"),
        _REFERENCE.replace("that limit", "the upper limit"),
        _REFERENCE.replace("allows", "never allows"),
        _REFERENCE.replace("true,", "true and high_inclusive set to false,"),
    ],
)
def test_boundary_reports_need_one_consistent_request_before_reading(query):
    _boundary(query=query, reads=0)


def test_a_report_still_needs_a_unique_validator_and_the_actual_comparison():
    _boundary(query=_REPORT, rival=_BAND, reads=0)
    _boundary(query=_REPORT, stale="__call__", reads=1)
    _boundary(
        query=_REPORT,
        text=_BAND.replace("reading >= self.high", "reading >= self.low") + "# " + _REPORT,
        reads=1,
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("rules out", "accepts"),
        ("upper", "lower"),
        ("rules out", "never rejects"),
        ("a measurement", "nothing"),
        ("a measurement", "a test"),
        ("right on", "above"),
        ("false.", "false and low_inclusive is true."),
        ("Band", "Missing"),
        ("high_inclusive", "other_inclusive"),
        ("false.", "false. Where is it used?"),
    ],
)
def test_inconsistent_bound_requests_do_not_read_the_checkout(old, new):
    _boundary(query=_BOUND.replace(old, new), reads=0)


@pytest.mark.parametrize(
    "old,new",
    [
        ("self.high = high", "self.high = low"),
        ("self.high_inclusive = high_inclusive", "self.high_inclusive = not high_inclusive"),
        ("*, low_inclusive=True, high_inclusive=True", "*, low_inclusive=True"),
        ("self.label =", "self.high_inclusive = False\n        self.label ="),
        ("self.high is not None", "self.low is not None"),
        ("if self.high_inclusive else reading", "if self.low_inclusive else reading"),
        ("reading > self.high", "other > self.high"),
        ("reading >= self.high", "other >= self.high"),
        ("reading >= self.high", "reading >= self.low"),
        ("reading >= self.high", "reading > self.high"),
        ("reading > self.high", "reading >= self.high"),
        ("reading >= self.high", "reading <= self.high"),
        ("if self.high is not None", "reading = other\n        if self.high is not None"),
        ("raise ValueError(note)", "return note"),
        ("return reading", "return None"),
        ("def __call__", "@decorate\n    def __call__"),
        ("return reading", "return reading\n    __call__ = other"),
        ("return reading", "return reading\nBand.__init__ = other"),
        ("return reading", "return reading\nsetattr(Band, '__call__', other)"),
        ("return reading", "return reading\n    def override(self): self.high = 0"),
        ("return reading", "return reading\n    def __new__(cls): return object()"),
        ("self.label =", "self.__class__ = other\n        self.label ="),
        ("self.label =", "self.high_inclusive = (high_inclusive := False)\n        self.label ="),
        ("note = self.label", "reading = 0"),
    ],
)
def test_a_comparison_requires_unchanged_parameters_and_a_rejection(old, new):
    assert old in _BAND
    _boundary(text=_BAND.replace(old, new) + "\n# " + _BOUND + "\n")


@pytest.mark.parametrize("stale", ["Band", "__init__", "__call__"])
def test_the_class_and_both_methods_need_current_spans(stale):
    _boundary(stale=stale)


def test_ambiguous_owners_cannot_be_resolved_from_either_comparison():
    _boundary(rival=_BAND, reads=0)
    _boundary(
        rival=_BAND.replace("Band", "Spare") + "    def high_inclusive(self): pass\n",
        query=_BOUND.replace("Band", "WideBand"),
        text=_BAND.replace("Band", "WideBand"),
        reads=0,
    )


def test_validator_evidence_reuses_the_tree_and_skips_oversized_candidate_sets(monkeypatch):
    catalog, sources = _bound_catalog(_BAND, "class Empty: pass\n")
    crowded = "".join(_BAND.replace("Band", f"Band{i}") for i in range(33))
    large, many = _bound_catalog(_BAND, crowded)
    tree = ast.parse(_BAND)
    parse = Mock(wraps=ast.parse)
    monkeypatch.setattr(ast, "parse", parse)
    assert set(interval_sites(catalog, sources, {_BOUNDS: tree}).values()) == {_BOUNDS}
    assert not interval_sites(large, many, {})
    parse.assert_not_called()


_PROPERTY = "property(lambda self: True, lambda self, flag: None)"
_DERIVED = _BAND.replace("class Band:", "class Band(Base):")


@pytest.mark.parametrize(
    "text",
    [
        _BAND + "Band.high_inclusive = " + _PROPERTY,
        _BAND + "Band.high = " + _PROPERTY,
        _BAND + "Band.__getattribute__ = other",
        _BAND + "Band.__setattr__ = other",
        "class Base:\n    high_inclusive = " + _PROPERTY + "\n" + _DERIVED,
        "class Base:\n    def __getattribute__(self, key): return True\n" + _DERIVED,
        "class Parent:\n    high = " + _PROPERTY + "\nclass Base(Parent): pass\n" + _DERIVED,
        "class Base: pass\n" + _DERIVED + "Base.high_inclusive = " + _PROPERTY,
        "from elsewhere import Base\n" + _DERIVED,
        "from elsewhere import ABC\nclass Base(ABC): pass\n" + _DERIVED,
    ],
)
def test_descriptors_and_custom_attribute_access_can_change_the_stored_bound(text):
    _boundary(text=text, reads=1)


def test_an_abstract_base_can_leave_the_bound_and_flag_unchanged():
    text = """\
from abc import ABC, abstractmethod
class Base(ABC):
    @abstractmethod
    def __call__(self, reading): ...
"""
    _boundary((_BOUNDS,), text=text + _DERIVED, reads=1)


def test_an_exclusive_method_name_does_not_imply_a_boundary_flag() -> None:
    text = """class Options:
    def check_mutually_exclusive(self, minimum, maximum):
        if minimum and maximum: raise ValueError('minimum and maximum are mutually exclusive')
"""
    _boundary(
        (_BOUNDS,),
        query="Which check rejects minimum and maximum in check_mutually_exclusive?",
        text=text,
        rival="class Other:\n    pass\n",
        reads=1,
    )


def test_a_method_named_like_a_flag_does_not_state_a_setting() -> None:
    text = """class Options:
    def max_exclusive(self, value, maximum):
        if value >= maximum: raise ValueError('value must be less than the maximum')
"""
    _boundary(
        (_BOUNDS,),
        query="Which check in max_exclusive rejects a value equal to the maximum?",
        text=text,
        rival="class Other:\n    pass\n",
        reads=1,
    )
