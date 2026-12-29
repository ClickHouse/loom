"""A spelling needs a rule and the use of the accepted text."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_RULE = "lib/syntax.py"
_USER = "lib/fields.py"
_OTHER = "lib/extra.py"
_PACKAGE = "lib/__init__.py"
_OPTIONS = """\
import re

TOKENS = {
    "WORD": re.compile(r"\\b(client[._]id|team[._](name|key)|units?)\\b"),
    "EMPTY": re.compile(r"\\bnone\\b"),
}

class Scanner:
    def __init__(self, raw, *, tokens):
        self.raw = raw
        self.tokens = tokens

    def read_word(self, pattern):
        return pattern.match(self.raw)
"""
_CONVERT = """\
from .syntax import Scanner, TOKENS

def parse(raw):
    return read_label(Scanner(raw, tokens=TOKENS))

def read_label(scan: Scanner):
    found = scan.read_word(scan.tokens["WORD"])
    if found is not None:
        return as_label(found[0])
    raise ValueError()

def as_label(text):
    return text.replace(".", "_")
"""
_FIELDS = """\
import re

VALID = re.compile(r"[a-z0-9]|[a-z0-9][a-z0-9._-]*[a-z0-9]", re.ASCII | re.IGNORECASE)

def normalize(value: str, *, strict=False):
    if strict and not VALID.fullmatch(value):
        raise ValueError(value)
    return value.lower().replace("_", "-")
"""
_ORIGINAL = """\
from . import syntax

class Parcel:
    def label(self, raw: str) -> str:
        syntax.normalize(raw, strict=True)
        return raw
"""
_ALIAS = {_RULE: _OPTIONS, _USER: _CONVERT, _PACKAGE: ""}
_KEPT = {_RULE: _FIELDS, _USER: _ORIGINAL, _PACKAGE: ""}
_SPELL = (
    "Our input uses client.id instead of client_id. "
    "Which rule accepts the dotted spelling, and how is it normalized to the same name?"
)
_CHECK = (
    "Our validator accepts Red_Box as written but rejects Red_Box_. "
    "Which rule forbids the trailing underscore, and why does the accepted label keep its case?"
)


@pytest.mark.parametrize(
    "files,query",
    [
        (_ALIAS, _SPELL),
        (_ALIAS, _SPELL.replace("client.id", "team.key").replace("client_id", "team_key")),
        (_KEPT, _CHECK),
        (_KEPT, _CHECK.replace("Red_Box", "Other_Tag")),
    ],
)
def test_a_rule_and_use_of_the_same_spelling(files: dict[str, str], query: str) -> None:
    _check(files, query, (_RULE, _USER), links=())


def test_the_report_can_ask_about_the_result_first() -> None:
    query = (
        "Our input uses team.name instead of team_name. "
        "How is it normalized to the same name, and which rule accepts the dotted spelling?"
    )
    _check(_ALIAS, query, (_USER, _RULE), links=())


@pytest.mark.parametrize("files,query,target", [(_ALIAS, _SPELL, 2), (_KEPT, _CHECK, 0)])
def test_the_same_evidence_can_confirm_an_indexed_call(
    files: dict[str, str], query: str, target: int
) -> None:
    _check(files, query, (_RULE, _USER), links=((1, 1, 0, target),))


@pytest.mark.parametrize("argument", ["cursor", "another"])
def test_an_intermediate_reader_must_forward_the_typed_receiver(argument: str) -> None:
    source = _CONVERT.replace("return read_label(Scanner", "return forwarded(Scanner")
    source += f"\ndef forwarded(cursor: Scanner): return read_label({argument})\n"
    rules = _OPTIONS.replace('units?)\\b")', 'units?)\\b", re.VERBOSE)').replace(
        "client[._]id", "client [._] id"
    )
    _check(
        _ALIAS | {_RULE: rules, _USER: source},
        _SPELL,
        (_RULE, _USER) if argument == "cursor" else (),
        links=(),
    )


@pytest.mark.parametrize(
    "files,query,path,old,new",
    [
        (_ALIAS, _SPELL, _RULE, "[._]id", "[.-]id"),
        (_ALIAS, _SPELL, _RULE, "client[._]id", "client|client[._]id"),
        (_ALIAS, _SPELL, _RULE, "client[._]id", "client.+id"),
        (_ALIAS, _SPELL, _RULE, "self.tokens = tokens", "self.tokens = {}"),
        (_ALIAS, _SPELL, _RULE, "class Scanner:", "class Scanner(Redirect):"),
        (
            _ALIAS,
            _SPELL,
            _RULE,
            "self.tokens = tokens",
            "self.tokens = tokens\n        self.tokens.clear()",
        ),
        (_ALIAS, _SPELL, _RULE, "return pattern.match(self.raw)", "return None"),
        (_ALIAS, _SPELL, _RULE, "pattern.match(self.raw)", "pattern.match(self.other)"),
        (_ALIAS, _SPELL, _RULE, "return pattern", "assert False\n        return pattern"),
        (_ALIAS, _SPELL, _RULE, "import re", "import custom as re"),
        (_ALIAS, _SPELL, _USER, "tokens=TOKENS", "tokens=OTHER"),
        (_ALIAS, _SPELL, _USER, "return read_label", "return other"),
        (_ALIAS, _SPELL, _USER, "def parse(raw):", "def parse(raw, TOKENS=None):"),
        (_ALIAS, _SPELL, _USER, '["WORD"]', '["EMPTY"]'),
        (_ALIAS, _SPELL, _USER, "scan: Scanner", "scan: Alternate"),
        (_ALIAS, _SPELL, _USER, "return as_label(found[0])", "return as_label(other)"),
        (_ALIAS, _SPELL, _USER, "return text.replace", "return other.replace"),
        (_ALIAS, _SPELL, _USER, 'replace(".", "_")', 'replace("_", ".")'),
        (_ALIAS, _SPELL, _USER, "from .syntax", "from .wrong"),
        (_KEPT, _CHECK, _RULE, "VALID.fullmatch", "VALID.match"),
        (_KEPT, _CHECK, _RULE, "not VALID", "VALID"),
        (_KEPT, _CHECK, _RULE, "0-9]", "0-9_]"),
        (_KEPT, _CHECK, _RULE, "re.ASCII | re.IGNORECASE", "re.ASCII"),
        (_KEPT, _CHECK, _RULE, "raise ValueError(value)", "return value"),
        (_KEPT, _CHECK, _USER, "strict=True", "strict=False"),
        (_KEPT, _CHECK, _USER, "syntax.normalize", "raw = syntax.normalize"),
        (_KEPT, _CHECK, _USER, "return raw", "return raw.lower()"),
        (_KEPT, _CHECK, _USER, "from . import syntax", "from other import syntax"),
        (_KEPT, _CHECK, _USER, "class Parcel:", "syntax.normalize = str\nclass Parcel:"),
    ],
)
def test_disconnected_spelling_evidence_cannot_choose_a_pair(
    files: dict[str, str], query: str, path: str, old: str, new: str
) -> None:
    assert old in files[path]
    _check(files | {path: files[path].replace(old, new)}, query, (), links=())


@pytest.mark.parametrize("files,query", [(_ALIAS, _SPELL), (_KEPT, _CHECK)])
def test_another_consumer_makes_the_spelling_ambiguous(files: dict[str, str], query: str) -> None:
    other = files[_USER].replace("Parcel", "Package").replace("read_label", "read_other")
    _check(files | {_OTHER: other}, query, (), links=())


@pytest.mark.parametrize(
    "query",
    [
        _SPELL.replace("client.id", "client.name"),
        _SPELL.replace("dotted", "hyphenated"),
        _SPELL.replace("client.id", "nope.id").replace("client_id", "nope_id"),
        _SPELL.replace("same name", "uppercase name"),
        _SPELL.replace("same name", "different canonical name"),
        _SPELL.replace("input uses", "input rejects"),
        _SPELL.replace("input uses", "input cannot use"),
        _SPELL.replace("normalized", "encoded as UTF-8 and normalized"),
        _CHECK.replace("keep its case", "strip its prefix and keep its case"),
        _CHECK.replace("trailing underscore", "first trailing underscore and final digits"),
        _CHECK.replace("trailing", "leading"),
        _CHECK.replace("trailing", "leading and trailing"),
        _CHECK.replace("trailing underscore", "trailing underscores and hyphens"),
        _CHECK.replace("its case", "its case and remove the prefix"),
        _CHECK.replace("keep its case", "keep its length"),
        _CHECK.replace("validator accepts", "validator rejects"),
        _CHECK.replace("Red_Box_", "Red_Box2"),
        _CHECK.replace("rejects", "accepts"),
    ],
)
def test_a_nearby_rule_cannot_explain_different_observations(query: str) -> None:
    _check(_KEPT if "validator" in query else _ALIAS, query, (), links=())


def test_a_spelling_does_not_relax_the_passage_reader_gate() -> None:
    catalog = _catalog(_ALIAS, links=())
    read = Mock(return_value=_ALIAS)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert deferred and not deferred.shortlist(
        "client.id instead of client_id", expected_commit=_REV
    )
    read.assert_not_called()


def test_a_catalog_without_a_corresponding_call_does_not_walk_source() -> None:
    files = _KEPT | {_USER: _ORIGINAL.replace("strict=True", "strict=False")}
    with patch("loom.file_spelling_pairs.source_tree") as tree:
        _check(files, _CHECK, (), links=())
        tree.assert_not_called()


@pytest.mark.parametrize(
    "files,query,path,addition",
    [
        (_ALIAS, _SPELL, _RULE, 'TOKENS["WORD"] = TOKENS["EMPTY"]'),
        (_ALIAS, _SPELL, _USER, "TOKENS.clear()"),
        (_ALIAS, _SPELL, _USER, 'TOKENS.update({"WORD": None})'),
        (_ALIAS, _SPELL, _USER, "other = TOKENS\nother.clear()"),
        (_ALIAS, _SPELL, _USER, "def leak(scan):\n    tmp = scan.tokens\n    tmp.clear()"),
        (_ALIAS, _SPELL, _USER, "def leak(scan):\n    mutate(scan.tokens)"),
        (_ALIAS, _SPELL, _RULE, "Scanner.read_word = other"),
        (_ALIAS, _SPELL, _PACKAGE, "syntax = other"),
        (_ALIAS, _SPELL, _RULE, "re.compile = other"),
        (_ALIAS, _SPELL, _OTHER, "from .syntax import TOKENS as table\ntable.clear()"),
        (_ALIAS, _SPELL, _OTHER, "from .syntax import Scanner\nScanner.read_word = other"),
        (_KEPT, _CHECK, _USER, "Parcel.label = lambda self, raw: raw"),
        (_KEPT, _CHECK, _RULE, "VALID = another_pattern"),
        (_KEPT, _CHECK, _PACKAGE, "def __getattr__(name): return other"),
        (_KEPT, _CHECK, _USER, "setattr(syntax, key, other)"),
        (_KEPT, _CHECK, _OTHER, "from . import syntax\nsyntax.normalize = other"),
        (_KEPT, _CHECK, _OTHER, "from . import syntax as s\nsetattr(s, key, other)"),
    ],
)
def test_a_replaced_binding_cannot_supply_spelling_evidence(
    files: dict[str, str], query: str, path: str, addition: str
) -> None:
    changed = files | {path: files.get(path, "") + "\n" + addition + "\n"}
    _check(changed, query, (), links=())


def test_a_sibling_writing_its_own_instance_does_not_patch_the_validator() -> None:
    extra = """\
from . import syntax
class Other:
    def store(self, key, value):
        setattr(self, key, value)
"""
    _check(_KEPT | {_OTHER: extra}, _CHECK, (_RULE, _USER), links=())


@pytest.mark.parametrize("result", ["text", "None", "(text, None)[1]"])
def test_a_wrapper_needs_to_use_the_replaced_spelling(result: str) -> None:
    wrapped = _CONVERT.replace(
        'return text.replace(".", "_")', 'return pack(text.replace(".", "_"))'
    )
    wrapped += f"\ndef pack(text): return {result}\n"
    _check(_ALIAS | {_USER: wrapped}, _SPELL, (_RULE, _USER) if result == "text" else (), links=())


def test_a_generator_does_not_validate_on_call() -> None:
    changed = _FIELDS.replace("return value.lower()", "return (yield value.lower())")
    _check(_KEPT | {_RULE: changed}, _CHECK, (), links=())


@pytest.mark.parametrize(
    "files,query,member", [(_ALIAS, _SPELL, "read_word"), (_KEPT, _CHECK, "normalize")]
)
def test_a_call_needs_the_exact_declaration_span(
    files: dict[str, str], query: str, member: str
) -> None:
    catalog = _catalog(files, links=())
    (row,) = catalog._owners[member]
    stale = replace(catalog, _owners={**catalog._owners, member: (replace(row, end=row.end + 1),)})
    local = stale.with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(query, expected_commit=_REV)


def test_a_returning_check_can_reject_by_raising() -> None:
    guard = """\
    if not raw:
        raise ValueError()
    try:
        syntax.normalize(raw, strict=True)
    except ValueError:
        raise TypeError()
    else:
        return raw
"""
    user = _ORIGINAL.partition("        syntax.normalize")[0] + "".join(
        "    " + line for line in guard.splitlines(keepends=True)
    )
    _check(_KEPT | {_USER: user}, _CHECK, (_RULE, _USER), links=())


@pytest.mark.parametrize("mutation", ["", "untyped", "escape"])
def test_a_dictionary_writable_by_an_unrelated_receiver(mutation: str) -> None:
    source = """\

class Box:
    pass

class Property:
    def __get__(self, box: Box, owner):
        fields = box.__dict__
        fields[self.key] = self.value
"""
    if mutation == "untyped":
        source = source.replace("box: Box", "box")
    if mutation == "escape":
        source += "        publish(fields)\n"
    _check(
        _KEPT | {_USER: _ORIGINAL + source}, _CHECK, () if mutation else (_RULE, _USER), links=()
    )


def test_a_large_pattern_cannot_expand_the_spelling_budget() -> None:
    text = _OPTIONS.replace("units?", "|".join(f"field{i}" for i in range(100)))
    _check(_ALIAS | {_RULE: text}, _SPELL, (), links=())


def test_a_large_checkout_cannot_supply_spelling_evidence() -> None:
    files = _KEPT | {f"lib/notes{i}.py": "#" + "α" * 110_000 + "\n" for i in range(5)}
    _check(files, _CHECK, (), links=())


def test_a_different_separator_can_be_the_normal_form() -> None:
    query = (
        "The agent uses task_port in place of task.port. "
        "Which pattern allows the underscore, and how do we map it to the canonical key?"
    )
    files = _ALIAS | {
        _RULE: _OPTIONS.replace("client[._]id", "task[_.]port"),
        _USER: _CONVERT.replace('".", "_"', '"_", "."'),
    }
    _check(files, query, (_RULE, _USER), links=())


@pytest.mark.parametrize("competing", [False, True])
def test_a_character_class_needs_the_reported_consumer(competing: bool) -> None:
    query = (
        "Our invoice reader accepts LOT_CODE but rejects LOT_CODE_. "
        "Which pattern rejects the last underscore, and why does the invoice reader retain the original spelling?"
    )
    files = {
        _PACKAGE: "",
        _RULE: """\
import re

FORMAT = re.compile(r"[A-Z]|[A-Z][A-Z_]*[A-Z]")
def check_identifier(identifier, *, enforce=False):
    if enforce and not FORMAT.fullmatch(identifier):
        raise ValueError(identifier)
    return identifier.lower()
""",
        _USER: """\
from . import syntax
def read_invoice(identifier):
    syntax.check_identifier(identifier, enforce=True)
    return identifier
""",
    }
    if competing:
        files[_OTHER] = 'def invoice_reader(record): return record.invoice_code("LOT_CODE")\n'
    _check(files, query, () if competing else (_RULE, _USER), links=())


@pytest.mark.parametrize(
    "body",
    [
        "if False: return read_label(scan)\n    return None",
        "return None\n    return read_label(scan)",
        "def ghost(): return read_label(scan)\n    return other(scan)",
        "return True or read_label(scan)",
    ],
)
def test_an_unreachable_helper_does_not_forward_a_typed_receiver(body: str) -> None:
    source = _CONVERT.replace("return read_label(Scanner", "return forwarded(Scanner")
    source += f"\ndef forwarded(scan: Scanner):\n    {body}\n"
    _check(_ALIAS | {_USER: source}, _SPELL, (), links=())
