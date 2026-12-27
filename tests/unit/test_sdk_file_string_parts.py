"""Only operations on the named string components identify a formatting or parsing site."""

from __future__ import annotations

import ast
from unittest.mock import Mock

import pytest
from loom.file_catalog import from_files

from tests.unit.test_sdk_file_validators import _SHA, _file

_PATH = "lib/parts.py"
_ORDER = (
    "Point me to the formatting code that determines the order of parcel labels. "
    "Why can a round trip through str() rearrange them?"
)
_PRINT = """\
class Parcel:
    def emit(self, title):
        yield title
        if self.labels:
            text = ','.join(sorted(self.labels))
            yield f'[{text}]'
        if self.notes:
            yield str(self.notes)

    def __str__(self):
        return ''.join(self.emit(self.title))
"""
_BOUNDARY = (
    "Given a source archive whose shipment code contains underscores, "
    "point out the line that picks the underscore marking the boundary between shipment code and revision."
)
_REPORT = (
    "My source archive's shipment code contains hyphens. "
    "Show me the line that picks the dash marking the boundary between the code and revision."
)
_PARSE = """\
def parse_bundle_filename(filename):
    if filename.endswith('.tar.gz'):
        stem = filename[:-len('.tar.gz')]
    elif filename.endswith('.zip'):
        stem = filename[:-len('.zip')]
    else:
        raise ValueError(filename)
    code_part, sep, revision_part = stem.rpartition('_')
    if not sep:
        raise ValueError(filename)
    if not code_part:
        raise ValueError(f'Invalid input (empty shipment code): {filename}')
    code = normalize_code(code_part)
    try:
        revision = Revision(revision_part)
    except ValueError:
        raise InvalidBundle(filename)
    return code, revision
"""


def _check(source, query, expected=(), *, rival="", stale="", reads=None):
    sources = {_PATH: source, "lib/revision.py": "class Revision: pass\n" + rival}
    files = []
    for path, text in sources.items():
        item = _file(path, text)
        for fn in ast.parse(text).body:
            if isinstance(fn, ast.FunctionDef):
                item["declarations"].append(
                    dict(
                        name=fn.name,
                        qualified_name=path[:-3].replace("/", ".") + "::" + fn.name,
                        kind="function",
                        start_line=fn.lineno,
                        end_line=fn.end_lineno,
                        tier="treesitter",
                    )
                )
        for row in item["declarations"]:
            if row["name"] == stale:
                row["end_line"] -= 1
        files.append(item)
    catalog = from_files(
        "org",
        "code-one",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(commit=_SHA, status="fresh")
        ),
        include_links=True,
    )
    assert catalog
    assert not catalog.shortlist(query, expected_commit=_SHA)
    read = Mock(return_value=sources)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(read, expected_commit=_SHA),
    ):
        assert local
        assert not local.shortlist(query, expected_commit="0" * 40)
        assert local.shortlist(query, expected_commit=_SHA) == expected
    if reads is not None:
        assert read.call_count == reads
    if expected:
        assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(sources)
        read.assert_called_once_with(_SHA, tuple(sources))


def test_a_formatted_field_reaches_the_string_through_a_generator_or_directly():
    _check(_PRINT, _ORDER, (_PATH,), rival=_PRINT.replace("Parcel", "Cart"))
    _check(
        "class Manifest:\n    def __str__(self): return '|'.join(sorted(self.tags))\n",
        "Which formatting code sorts Manifest.tags?",
        (_PATH,),
    )


def test_an_archive_suffix_check_precedes_a_right_split_on_the_named_separator():
    _check(_PARSE, _BOUNDARY, (_PATH,), rival="# " + _BOUNDARY + "\n")
    _check(
        _PARSE.replace("'_'", "'-'").replace("revision", "zone"),
        _BOUNDARY.replace("underscore", "hyphen").replace("revision", "zone"),
        (_PATH,),
    )


def test_a_separate_archive_report_supplies_the_full_field_and_separator():
    source = _PARSE.replace("'_'", "'-'")
    _check(source, _REPORT, (_PATH,))
    _check(
        source, _REPORT.replace("hyphens", "dashes").replace("the dash ", "the hyphen "), (_PATH,)
    )
    _check(
        _PARSE,
        _REPORT.replace("hyphens", "underscores").replace("the dash ", "the underscore "),
        (_PATH,),
    )
    _check(source.replace("shipment code", "item code"), _REPORT)
    _check(source.replace("empty shipment code", "empty code"), _REPORT)
    _check(source, _REPORT, rival=source.replace("parse_bundle", "parse_package"))


@pytest.mark.parametrize(
    "query",
    [
        _REPORT.replace("hyphens", "underscores"),
        _REPORT.replace("the dash", "the dot"),
        _REPORT.replace("the code and", "the label and"),
        _REPORT.replace("the code and", "the item code and"),
        _REPORT.replace("revision", "code"),
        _REPORT.replace("hyphens.", "hyphens?"),
        _REPORT + " Where are the results checked?",
    ],
)
def test_a_conflicting_archive_report_cannot_supply_a_boundary(query):
    _check(_PARSE.replace("'_'", "'-'"), query, reads=0)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("self.labels))", "self.notes))"),
        ("self.labels))", "other.labels))"),
        ("self.labels))", "self.labels, key=other))"),
        ("if self.labels:", "if self.notes:"),
        ("if self.labels:", "return\n        if self.labels:"),
        ("yield f'[{text}]'", "yield self.title"),
        ("yield f'[{text}]'", "yield f'[{other}]'"),
        ("yield f'[{text}]'", "yield f'[{text!r}]'"),
        ("yield f'[{text}]'", "text = other\n            yield text"),
        ("self.emit(self.title)", "self.other(self.title)"),
        ("self.emit(self.title)", "other.emit(self.title)"),
        ("self.emit(self.title)", "self.emit()"),
        ("return ''.join(self.emit(self.title))", "return ''  # ''.join(self.emit(self.title))"),
        ("def emit", "@wrap\n    def emit"),
        ("def __str__", "@wrap\n    def __str__"),
        ("class Parcel", "sorted = custom\nclass Parcel"),
        ("class Parcel", "from custom import sorted\nclass Parcel"),
        ("def emit(self, title)", "def emit(self, sorted)"),
        ("class Parcel:", "class Parcel:\n    def __init__(self): self.emit = other"),
        (
            "class Parcel:",
            "class Parcel:\n    def __init__(self): object.__setattr__(self, 'emit', other)",
        ),
        ("class Parcel:", "class Parcel:\n    def __init__(self): setattr(self, 'emit', other)"),
    ],
)
def test_the_sorted_field_must_reach_the_returned_string(old, new):
    _check(_PRINT.replace(old, new), _ORDER)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("rpartition", "partition"),
        ("rpartition('_')", "rpartition('-')"),
        ("rpartition('_')", "rpartition(separator)"),
        ("stem.rpartition", "other.rpartition"),
        ("filename[:-len('.zip')]", "filename[:-len('.tar.gz')]"),
        ("filename[:-len('.zip')]", "other[:-len('.zip')]"),
        ("filename.endswith('.zip')", "other.endswith('.zip')"),
        ("if not sep:", "if not code_part:"),
        ("if not code_part:", "if not revision_part:"),
        ("empty shipment code", "empty item code"),
        ("normalize_code(code_part)", "normalize_code(revision_part)"),
        ("Revision(revision_part)", "Revision(code_part)"),
        ("raise InvalidBundle(filename)", "pass"),
        ("return code, revision", "return revision, code"),
        ("return code, revision", "revision = alt\n    return code, revision"),
        ("def parse_bundle", "len = size\ndef parse_bundle"),
        ("def parse_bundle", "@wrap\ndef parse_bundle"),
    ],
)
def test_both_operands_must_come_from_the_requested_delimiter(old, new):
    _check(_PARSE.replace(old, new), _BOUNDARY, rival="# " + _BOUNDARY + "\n")


@pytest.mark.parametrize(
    ("source", "query", "name"),
    [
        (_PRINT, _ORDER, "Parcel"),
        (_PRINT, _ORDER, "emit"),
        (_PRINT, _ORDER, "__str__"),
        (_PARSE, _BOUNDARY, "parse_bundle_filename"),
    ],
)
def test_every_definition_needs_the_indexed_span(source, query, name):
    _check(source, query, stale=name)


def test_competing_owners_or_parsers_with_the_same_operands_abstain():
    _check(_PRINT, _ORDER, rival=_PRINT, reads=0)
    _check(_PARSE, _BOUNDARY, rival=_PARSE.replace("parse_bundle", "parse_archive"))
    _check(_PRINT + "\nParcel.emit = other\n", _ORDER)
    _check(_PRINT + "\nParcel = other\n", _ORDER)
    _check(_PARSE + "\nparse_bundle_filename = other\n", _BOUNDARY)


@pytest.mark.parametrize(
    "query",
    [
        _ORDER.replace("parcel", "shipment"),
        _ORDER.replace("rearrange them", "rearrange titles"),
        _ORDER.replace("str()", "repr()"),
        _ORDER.replace("str()", "Str()"),
        _ORDER.replace("parcel labels", "parcel.labels"),
        _ORDER.replace("determines", "reverses"),
        _ORDER + " Which line validates the input?",
        _BOUNDARY.replace("underscore", "hyphen", 1),
        _BOUNDARY.replace("shipment", "package", 1),
        _BOUNDARY.replace("picks the", "picks the first"),
        _BOUNDARY.replace("line", "test"),
        _BOUNDARY + " Where is it called?",
    ],
)
def test_conflicting_requests_need_no_checkout(query):
    _check(_PRINT + _PARSE, query, reads=0)


def test_comments_and_strings_cannot_name_the_operation():
    _check(_PARSE.replace("stem.rpartition('_')", "other  # stem.rpartition('_')"), _BOUNDARY)
    _check(_PRINT.replace("','.join(sorted(self.labels))", '"sorted(self.labels)"'), _ORDER)
    _check(_PRINT, _ORDER.replace("labels", "notes"))
    _check(_PARSE, _BOUNDARY.replace("revision", "count"))
    _check(_PARSE, _BOUNDARY.replace("underscore", "hyphen"))


def test_a_second_parser_with_a_stale_span_still_competes():
    _check(
        _PARSE,
        _BOUNDARY,
        rival=_PARSE.replace("parse_bundle", "read_bundle"),
        stale="read_bundle_filename",
    )


def test_a_direct_split_can_return_the_fields_without_converting_them():
    source = (
        _PARSE.partition("    if not code_part")[0]
        .replace("code_part", "team")
        .replace("revision_part", "rank")
    )
    _check(
        source + "    return team, rank\n",
        "For an archive filename whose team includes underscores, which line picks the last underscore separating team and rank?",
        (_PATH,),
    )


def test_unrelated_calls_skip_parsing_and_selected_modules_share_their_tree(monkeypatch):
    from hashlib import sha256

    from loom.file_string_parts import string_sites

    from tests.unit.test_sdk_file_validators import _catalog

    unrelated = "class Ticket:\n    def __str__(self): return str(sorted(self.tags))\n    def lookup(self): return self.name.rpartition('-')\n"
    catalog, sources = _catalog(_PRINT, unrelated, mode="absent")
    first = next(iter(sources))
    parse = Mock(wraps=ast.parse)
    monkeypatch.setattr(ast, "parse", parse)
    trees = {}
    for _ in range(2):
        assert list(
            string_sites(catalog, sources, trees, lambda s: sha256(s.encode()).digest()).values()
        ) == [first]
    parse.assert_called_once_with(_PRINT)


@pytest.mark.parametrize(
    "write",
    [
        "self.__dict__['emit'] = replacement",
        "self.__dict__[key] = replacement",
        "vars(self)['emit'] = replacement",
        "self.__dict__.update(emit=replacement)",
        "self.__dict__.__setitem__('emit', replacement)",
        "self.__dict__ = {'emit': replacement}",
    ],
)
def test_instance_dictionary_writes_can_replace_the_generator(write):
    init = f"""\
def replacement(title): return ['replacement']
class Parcel:
    title = 'label'
    def __init__(self, key='emit'): {write}
"""
    _check(_PRINT.replace("class Parcel:", init), _ORDER)


@pytest.mark.parametrize(
    "binding",
    [
        "    __getattribute__ = redirect",
        "    @wrap\n    def __getattribute__(self, key): return redirect(self, key)",
        "Parcel.__getattribute__ = redirect",
    ],
)
def test_an_attribute_hook_can_redirect_the_generator_even_without_an_indexed_method(binding):
    hook = """\
def wrap(fn): return fn
def redirect(self, key):
    if key == 'emit':
        return lambda title: ['replacement']
    return object.__getattribute__(self, key)
"""
    _check(
        hook
        + _PRINT.replace("class Parcel:", "class Parcel:\n    title = 'label'")
        + binding
        + "\n",
        _ORDER,
    )


def test_an_unrelated_instance_dictionary_key_keeps_the_formatter():
    init = "class Parcel:\n    def __init__(self): self.__dict__['title'] = 'label'"
    _check(_PRINT.replace("class Parcel:", init), _ORDER, (_PATH,))
