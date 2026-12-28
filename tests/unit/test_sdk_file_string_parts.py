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
_ROUND_TRIP = (
    "Why do the labels in a parcel come back in a different order after a round trip via str()? "
    "I’m looking for the formatting step that chooses the order."
)
_MOVED = (
    "After I round-trip a parcel through str(), its labels have moved around. "
    "Show me the part of formatting that sets their order and explain why it changes."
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
_EMBEDDED = (
    "Our archive filename has a hyphenated shipment code. "
    "Which line decides which dash separates the code from the revision?"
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


@pytest.mark.parametrize("query", [_ROUND_TRIP, _MOVED])
def test_the_round_trip_can_name_the_field_before_the_formatting_request(query):
    _check(_PRINT, query, (_PATH,), rival=_PRINT.replace("Parcel", "Crate"))
    _check(_PRINT.replace("sorted(self.labels)", "sorted(self.notes)"), query)
    _check(_PRINT, query.replace("labels", "notes"))
    _check(_PRINT, query, rival=_PRINT, reads=0)


def test_a_named_field_in_a_round_trip_still_needs_a_sorted_join():
    query = (
        "Why do the tags of a manifest return in a different order after a round-trip through str()? "
        "Which formatter determines the order?"
    )
    source = "class Manifest:\n    def __str__(self): return '|'.join(sorted(self.tags))\n"
    _check(source, query, (_PATH,))
    _check(source.replace("sorted(self.tags)", "self.tags"), query)


@pytest.mark.parametrize(
    "query",
    [
        _ROUND_TRIP.replace("parcel", "crate"),
        _ROUND_TRIP.replace("str()", "repr()"),
        _ROUND_TRIP.replace("str()", "Str()"),
        _ROUND_TRIP.replace("different", "same"),
        _ROUND_TRIP.replace("chooses", "reverses"),
        _ROUND_TRIP.replace("the order.", "the order of notes."),
        _ROUND_TRIP.replace("formatting step", "parsing step"),
        _ROUND_TRIP + " Where does it validate them?",
        _MOVED.replace("their order", "its order"),
        _MOVED.replace("its labels", "a crate's labels"),
        _MOVED.replace("why it changes", "how it validates the labels"),
        "After I round-trip a revision through str(), its labels have moved around. "
        "Which check validates the labels?",
    ],
)
def test_a_round_trip_cannot_override_a_conflicting_operation_or_owner(query):
    _check(_PRINT, query, reads=0)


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
    ("description", "word", "symbol"),
    [
        ("a hyphenated", "dash", "-"),
        ("a dotted", "period", "."),
        ("an underscore-separated", "underscore", "_"),
        ("a plus-delimited", "plus", "+"),
    ],
)
def test_a_separator_description_must_match_the_named_boundary(description, word, symbol):
    query = _EMBEDDED.replace("a hyphenated", description).replace("dash", word)
    source = _PARSE.replace("'_'", repr(symbol))
    _check(source, query, (_PATH,))
    _check(source.replace("shipment code", "item code"), query)
    _check(source.replace("rpartition", "partition"), query)
    _check(source, query, rival=source.replace("parse_bundle", "read_packet"))


def test_the_short_boundary_question_can_use_the_full_field_label():
    source = _PARSE.replace("shipment code", "route code").replace("revision", "rank")
    query = (
        "An archive has an underscore-separated route code. "
        "Find the step that selects the rightmost underscore separating route code from rank."
    )
    _check(source, query, (_PATH,))
    _check(source, query.replace("rank", "level"))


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
        _EMBEDDED.replace("hyphenated", "dotted"),
        _EMBEDDED.replace("dash", "dot"),
        _EMBEDDED.replace("the code from", "the item code from"),
        _EMBEDDED.replace("the code from the revision", "the revision from the code"),
        _EMBEDDED.replace("which dash", "the first dash"),
        _EMBEDDED.replace("line", "test"),
        _EMBEDDED.split(". ")[0] + ". Which step formats the revision?",
        _EMBEDDED.replace("shipment code.", "shipment code?"),
        _EMBEDDED + " Which step formats the revision?",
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
    trees: dict[str, ast.Module] = {}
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


def test_a_sort_field_and_owner_are_not_two_requested_declarations() -> None:
    source = _PRINT.replace("Parcel", "ParcelItem").replace("labels", "label_names")
    rival = "class Rival:\n    def label_names(self): pass\n"
    question = _MOVED.replace("parcel", "ParcelItem").replace("labels", "label_names")
    _check(source, question, (_PATH,), rival=rival, reads=1)
    _check(source.replace("sorted(self.label_names)", "self.label_names"), question, rival=rival)
    _check(source, question.replace("their order", "its order"), rival=rival, reads=0)
    _check(source, question.replace("str()", "repr()"), rival=rival)
    _check(
        source,
        "After I round-trip a ParcelItem through repr(), its label_names have moved around. "
        "Which formatter sets the order of label_names?",
        rival=rival,
        reads=0,
    )
    _check(source, question.replace("have moved around", "have not moved around"), rival=rival)


def test_two_questions_with_no_independent_targets_cannot_use_report_names() -> None:
    _check(
        "class ParcelItem: pass\n",
        "After I round-trip a ParcelItem through str(), its label_names have moved around. "
        "Where does the formatter set the order and where does the parser restore it?",
        rival="class Release:\n    def label_names(self): pass\n",
        reads=0,
    )
    _check(
        "class Package:\n    def package_name(self): pass\n",
        "Our archive filename has a hyphenated package_name. "
        "Where does the dot separate package_name from release_tag and where does the parser validate it?",
        rival="class Release:\n    def release_tag(self): pass\n",
        reads=0,
    )


def test_embedded_questions_and_missing_targets_cannot_establish_two_locations() -> None:
    for query in (
        "I know where ParcelItem is formatted. Which formatter determines the order of label_names?",
        "Where does ParcelItem load its data? Where is label_names stored? Which formatter sets the order?",
        "Where does ParcelItem load its data? Where is label_names stored? Why does the formatter change the order?",
        "Where does ParcelItem load its data? Where is label_names stored? Does the formatter set the order?",
        "Where does ParcelItem load its data? Where is label_names stored and when does the formatter set the order?",
        "Where does ParcelItem load its data? Where is label_names stored and does the formatter set the order?",
        "Where does ParcelItem load its data? Where is label_names stored, is the order set by the formatter?",
        "Where does ParcelItem load its data and can the formatter set the order? Where is label_names stored?",
        "Can the formatter set the order and where does ParcelItem load its data? Where is label_names stored?",
    ):
        _check(
            "class ParcelItem: pass\n",
            query,
            rival="class Release:\n    def label_names(self): pass\n",
            reads=0,
        )
    _check(
        "class PackageName: pass\n",
        "I know how the archive's hyphenated PackageName is built. Which dot separates the code from ReleaseTag?",
        rival="class ReleaseTag: pass\n",
        reads=0,
    )


@pytest.mark.parametrize(
    "question",
    [
        "After I round-trip a ParcelItem through repr(), its label_names are in a different order. Which formatter changes them?",
        "After I round-trip a ParcelItem through repr(), its label_names have moved around. Which formatter rearranges them?",
        "After I round-trip a ParcelItem through str(), its label_names have not moved around. Which formatter rearranges them?",
        "After I round-trip a ParcelItem through repr(), its label_names have moved around. Which formatter shuffles them?",
        "The formatter in ParcelItem changes label_names. Which line sorts them?",
        "Which formatter outputs the ParcelItem label_names in the same order?",
        "Which formatter prints the ParcelItem label_names in reverse order?",
        "Which formatter displays ParcelItem label_names in their original order?",
        "Which formatter for the ParcelItem emits label_names in the same order?",
        "Which formatter for the ParcelItem sets the order of label_names?",
        "Which formatter for the ParcelItem keeps the order of label_names?",
        "Which default formatter for the ParcelItem keeps the order of label_names?",
        "Which custom formatter for the ParcelItem orders label_names?",
        "Which formatter for ParcelItem orders label_names used in reports?",
        "Which formatter for the ParcelItem orders label_names selected by customers?",
        "Where does the formatter for ParcelItem order label_names used here?",
        "Which formatter for ParcelItem orders label_names created by the user?",
        "Where does ParcelItem select the default formatter for orders that sorts label_names?",
        "Where does ParcelItem choose a JSON formatter for ordered goods that orders label_names?",
        "Where does ParcelItem select a formatter for sorted orders that sorts label_names?",
        "Where does ParcelItem choose a formatter for round trip orders which orders label_names?",
        "Where does ParcelItem choose a formatter for resort tickets and sort label_names?",
        "Where does ParcelItem choose a formatter for label_names that sets their order?",
        "Where does ParcelItem choose a formatter for its orders that sorts label_names?",
        "Where is the formatter for ordered items that sorts label_names selected in ParcelItem?",
        "Which formatter for the ParcelItem keeps their order when formatting label_names?",
        "Where does the formatter for the ParcelItem order label_names?",
        "Where is the formatter for the ParcelItem that orders label_names?",
        "Which formatter for the ParcelItem orders the label_names in reverse?",
        "Which formatter for the ParcelItem preserves the order of label_names?",
        "Where is the formatter for customer orders that sorts the ParcelItem label_names?",
        "Where is the formatter for customer orders that orders the ParcelItem label_names?",
        "Where is the formatter for customer orders that preserves the order of ParcelItem label_names?",
        "Which formatter for the ParcelItem orders label_names?",
        "Which formatter in the ParcelItem class orders label_names?",
        "Which formatter for the ParcelItem does not order label_names?",
        "Which formatter for the ParcelItem can order label_names?",
        "Which formatter for the ParcelItem might still order label_names?",
        "Which formatter for the ParcelItem doesn't order label_names?",
    ],
)
def test_a_report_and_its_question_share_the_formatting_claim(question: str) -> None:
    _check(
        "class ParcelItem: pass\n",
        question,
        rival="class Release:\n    def label_names(self): pass\n",
        reads=0,
    )


def test_a_reported_operand_is_not_an_independent_location() -> None:
    _check(
        "class Package:\n    def package_name(self): pass\n",
        "Our archive filename has a hyphenated package_name. "
        "Where does the dot separate package_name from the revision and where does the parser validate release_tag?",
        rival="class Release:\n    def release_tag(self): pass\n",
        reads=0,
    )


@pytest.mark.parametrize(
    "request_text",
    [
        "Which line decides which dot separates the PackageName from the ReleaseTag?",
        "Which line splits PackageName and ReleaseTag on a dot?",
        "Which dot does the parser use to separate the ReleaseTag?",
        "Which line uses rpartition on a dot between PackageName and ReleaseTag?",
        "Where does the parser rsplit PackageName and ReleaseTag on a dot?",
        "Where does the parser split PackageName from ReleaseTag at a dot?",
        "Which step partitions PackageName and ReleaseTag at the last dot?",
        "What divides PackageName from ReleaseTag at a dot?",
        "Which dot is the delimiter between PackageName and ReleaseTag?",
        "Where does the parser separate ReleaseTag values?",
        "Where does the archive parser separate ReleaseTag from PackageName?",
        "Where does the parser not separate ReleaseTag from PackageName?",
        "Which code paths separate ReleaseTag from PackageName?",
        "How do we separate ReleaseTag from PackageName?",
        "Which dots separate ReleaseTag values?",
    ],
)
def test_a_conflicting_archive_report_cannot_be_answered_by_its_field_names(
    request_text: str,
) -> None:
    _check(
        "class PackageName: pass\n",
        "Our archive filename has a hyphenated PackageName. " + request_text,
        rival="class ReleaseTag: pass\n",
        reads=0,
    )


def test_a_question_about_a_report_does_not_request_its_operands() -> None:
    _check(
        "class ParcelItem: pass\n",
        "Why do the labels in a ParcelItem come back in a different order after a round trip via str()? "
        "Which formatter determines the order of label_names?",
        rival="class Release:\n    def label_names(self): pass\n",
        reads=0,
    )
    _check(
        "class PackageName: pass\n",
        "Our archive filename has a hyphenated shipment code. "
        "Which line in PackageName decides which dot separates the code from ReleaseTag?",
        rival="class ReleaseTag: pass\n",
        reads=0,
    )


def test_archive_fields_can_share_method_names() -> None:
    _check(
        "class Package:\n    def package_name(self): pass\n",
        "Our archive filename has a hyphenated package_name. "
        "Which line decides which dot separates the package_name from the release_tag?",
        rival="class Release:\n    def release_tag(self): pass\n",
        reads=0,
    )


@pytest.mark.parametrize(
    ("first", "second", "query"),
    [
        (
            "where",
            "submit_order",
            "Where does InvoiceBuilder.where() select a formatter and where does OrderService submit the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select the formatter? In the OrderService class, where is the order submitted?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter for invoices, where does OrderService submit the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter on demand, which method in OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter for order numbers? In OrderService, where is the order submitted?",
        ),
        (
            "select_formatter",
            "submit_order",
            "In InvoiceBuilder, which method selects a formatter for order numbers and in OrderService, which method submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select the formatter for the invoice? In OrderService, where is the order submitted?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select the formatter for the invoice and in OrderService, where is the order submitted?",
        ),
        (
            "select_formatter",
            "submit_order",
            "In InvoiceBuilder, where is the formatter selected? In OrderService, where is the order submitted?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter for the invoice? And where does OrderService submit the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter? And which method in OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Will you please show me where InvoiceBuilder selects a formatter and where OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "I'm trying to locate where InvoiceBuilder selects a formatter and I would like to find where OrderService submits the order.",
        ),
        (
            "select_formatter",
            "submit_order",
            "I would like to find where InvoiceBuilder selects a formatter. Will you tell me where OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter and how does OrderService submit the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter for order numbers and where does OrderService submit the order?",
        ),
        (
            "parse_shipment",
            "store_revision",
            "Our archive filename has a hyphenated shipment code. Where does InvoiceBuilder parse separate shipments and where does OrderService store the revision?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter and in which method does OrderService submit the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Show me where InvoiceBuilder selects a formatter and tell me where OrderService submits the order.",
        ),
        (
            "parse_shipment",
            "store_revision",
            "Our archive filename has a hyphenated shipment code. Where does InvoiceBuilder.parse_shipment() parse the shipment? Which method in OrderService stores the revision?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter and which method in OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Which method in InvoiceBuilder selects a formatter and which method in OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter for the invoice? Which method in OrderService submits the order?",
        ),
        (
            "select_formatter",
            "submit_order",
            "Where does InvoiceBuilder select a formatter for the invoice; which method in OrderService submits the order?",
        ),
        (
            "parse_shipment",
            "store_revision",
            "Our archive filename has a hyphenated shipment code. Where does InvoiceBuilder parse the shipment and where does OrderService store the revision?",
        ),
        (
            "parse_shipment",
            "store_revision",
            "Our archive filename has a dot-separated shipment code. Where does InvoiceBuilder parse the shipment and where does OrderService store the revision?",
        ),
        (
            "parse_shipment",
            "store_revision",
            "Our archive's shipment code contains hyphens. Where does InvoiceBuilder parse the shipment and where does OrderService store the revision?",
        ),
    ],
)
def test_two_separate_locations_can_mention_string_parts(
    first: str, second: str, query: str
) -> None:
    sources = {
        _PATH: f"class InvoiceBuilder:\n    def {first}(self): pass\n",
        "lib/sales.py": f"class OrderService:\n    def {second}(self): pass\n",
    }
    _check_locations(sources, query)


@pytest.mark.parametrize(
    "other",
    [
        "; which method in OrderService submits the",
        ", which method in OrderService submits the",
        ", and then where does OrderService submit the",
        " and then where does OrderService submit the",
        " and which helper in OrderService submits the",
        " and what helper in OrderService submits the",
        " and what module in OrderService submits the",
        " and which OrderService method submits the",
        " and what OrderService helper submits the",
        ", which OrderService function submits the",
        " and then which OrderService method submits the",
        "; which OrderService method submits the",
        " and which OrderService's method submits the",
        " and what part of OrderService submits the",
        " and which part of OrderService submits the",
        ", which part of OrderService submits the",
        "; which part of OrderService submits the",
        " and in OrderService, which method submits the",
        " and tell me where OrderService submits the",
        " and where does OrderService submit the",
        "? Which method in OrderService submits the",
    ],
)
@pytest.mark.parametrize(
    ("lead", "first", "object_name"),
    [
        ("Where does InvoiceBuilder select a formatter", "select_formatter", "order"),
        ("Where does InvoiceBuilder select a formatter", "select_formatter", "ordered items"),
        ("Where does InvoiceBuilder select a formatter", "select_formatter", "round trip tickets"),
        (
            "Our archive filename has a hyphenated shipment code. "
            "Where does the InvoiceBuilder parse separate shipments",
            "parse_shipment",
            "revision",
        ),
        (
            "Our archive filename has a hyphenated shipment code. "
            "Where does the InvoiceBuilder class parse separate shipments",
            "parse_shipment",
            "revision",
        ),
        (
            "Our archive filename has a hyphenated shipment code. "
            "Where does InvoiceBuilder parse separate shipments with tracking codes",
            "parse_shipment",
            "revision",
        ),
        (
            "Our archive filename has a hyphenated shipment code. "
            "Where does InvoiceBuilder parse separate shipments from the dock",
            "parse_shipment",
            "revision",
        ),
        (
            "Our archive filename has a hyphenated shipment code. "
            "Where does InvoiceBuilder parse separate shipments",
            "parse_shipment",
            "revision",
        ),
    ],
)
def test_each_request_keeps_its_own_modifiers(
    lead: str, first: str, object_name: str, other: str
) -> None:
    second = "submit_" + object_name.replace(" ", "_")
    sources = {
        _PATH: f"class InvoiceBuilder:\n    def {first}(self): pass\n",
        "lib/sales.py": f"class OrderService:\n    def {second}(self): pass\n",
    }
    _check_locations(sources, f"{lead}{other} {object_name}?")


@pytest.mark.parametrize("object_name", ["ordered items", "round trip tickets"])
def test_an_imperative_and_a_question_can_request_different_locations(object_name: str) -> None:
    second = "submit_" + object_name.replace(" ", "_")
    _check_locations(
        {
            _PATH: "class InvoiceBuilder:\n    def select_formatter(self): pass\n",
            "lib/sales.py": f"class OrderService:\n    def {second}(self): pass\n",
        },
        "I would like to find where InvoiceBuilder selects a formatter. "
        f"Will you tell me where OrderService submits the {object_name}?",
    )


@pytest.mark.parametrize("verb", ["sorts", "orders", "rearranges", "changes the order of"])
def test_a_relative_clause_can_qualify_the_formatter(verb: str) -> None:
    _check(
        "class InvoiceBuilder:\n    def select_formatter(self): pass\n",
        f"Where is the InvoiceBuilder formatter, which {verb} the labels from OrderService?",
        rival="class OrderService:\n    def submit_order(self): pass\n",
        reads=0,
    )


@pytest.mark.parametrize(
    "object_name",
    [
        "orders",
        "customer orders",
        "recent customer orders",
        "its orders",
        "their customer orders",
        "customer order numbers",
        "purchase order references",
        "recent customer order identifiers",
        "new customer order details",
        "customer orders in USD",
        "pending customer orders in the queue",
        "an order of goods",
        "the order of goods",
        "customer orders with tracking codes",
        "round trip tickets",
        "resort tickets",
        "sorted orders",
        "ordered resort tickets",
        "round trip orders",
        "round-trip travel",
        "ordered items",
        "sorted lists",
        "orders placed yesterday",
        "customer orders placed yesterday",
        "pending customer orders sent by mail",
        "cancelled orders booked last year",
        "orders from a customer",
    ],
)
@pytest.mark.parametrize(
    "selection",
    [
        "Where does InvoiceBuilder select a formatter for {}",
        "Where does InvoiceBuilder select the formatter for {}",
        "Where does InvoiceBuilder select the default formatter for {}",
        "Where does InvoiceBuilder choose a custom formatter for {}",
        "Where does InvoiceBuilder pick a JSON formatter for {}",
        "Where is the formatter for {} selected in InvoiceBuilder",
        "Where is the default formatter for {} chosen in InvoiceBuilder",
    ],
)
def test_a_formatter_can_target_business_orders(object_name: str, selection: str) -> None:
    _check_locations(
        {
            _PATH: "class InvoiceBuilder:\n    def select_formatter(self): pass\n",
            "lib/sales.py": "class OrderService:\n    def send_receipt(self): pass\n",
        },
        selection.format(object_name) + " and where does OrderService send the receipt?",
    )


@pytest.mark.parametrize(
    "modifier",
    [
        "for labels and notes, which sorts them",
        "for labels and notes, which sorts method names",
        "for labels and notes, which sorts file names",
        "for labels and notes, which orders them",
        "for labels, notes and package numbers, which rearranges them",
        "for labels and notes which keeps them and which sorts them",
    ],
)
def test_a_join_inside_the_object_cannot_split_a_relative_clause(modifier: str) -> None:
    _check("class Other: pass\n", f"Where is the revision formatter {modifier}?", reads=0)
    _check(
        "class InvoiceBuilder: pass\n",
        f"Where is the InvoiceBuilder formatter {modifier} for OrderService?",
        rival="class OrderService: pass\n",
        reads=0,
    )


@pytest.mark.parametrize(
    "join",
    [
        " and where does",
        ", and then where does",
        "; where does",
        "? Where does",
    ],
)
def test_a_shared_archive_report_applies_to_the_second_action(join: str) -> None:
    _check(
        "class PackageName: pass\n",
        "Our archive filename has a hyphenated PackageName. "
        f"Where does the parser validate it{join} the parser split ReleaseTag on a dot?",
        rival="class ReleaseTag: pass\n",
        reads=0,
    )


@pytest.mark.parametrize("first", ["archive's name", "archive's code", "archive filename's suffix"])
@pytest.mark.parametrize(
    "question",
    [
        "Where does ArchiveReader read the {first} and where does OrderService split the order?",
        "Where does ArchiveReader read the {first}, and then where does OrderService split the order?",
        "Where does ArchiveReader read the {first}? Which method in OrderService splits the order?",
        "Where does ArchiveReader read the {first}; which OrderService method splits the order?",
        "Where does OrderService split the order and where does ArchiveReader read the {first}?",
    ],
)
def test_an_archive_in_one_request_and_a_split_in_another_are_independent(
    first: str, question: str
) -> None:
    sources = {
        _PATH: "class ArchiveReader:\n    def read_archive(self): pass\n",
        "lib/sales.py": "class OrderService:\n    def split_order(self): pass\n",
    }
    if question.startswith("Where does OrderService"):
        sources = dict(reversed(list(sources.items())))
    _check_locations(sources, question.format(first=first))


@pytest.mark.parametrize(
    "modifier",
    [
        "dot-separated",
        "underscore-delimited",
        "comma-separated",
        "hyphen separated",
        "dash delimited",
    ],
)
def test_a_separator_adjective_in_a_possessive_report_is_not_a_split_action(modifier: str) -> None:
    report = f"Our archive filename's shipment code is {modifier}. "
    _check_locations(
        {
            _PATH: "class InvoiceBuilder:\n    def parse_shipment(self): pass\n",
            "lib/sales.py": "class OrderService:\n    def store_revision(self): pass\n",
        },
        report
        + "Where does InvoiceBuilder parse the shipment and where does OrderService store the revision?",
    )
    _check(
        "class ParcelItem: pass\n",
        report + "Where does the parser split ParcelItem from ReleaseTag?",
        rival="class ReleaseTag: pass\n",
        reads=0,
    )


def test_three_independent_locations_can_mention_string_parts() -> None:
    sources = {
        _PATH: "class InvoiceBuilder:\n    def select_formatter(self): pass\n",
        "lib/sales.py": "class OrderService:\n    def submit_order(self): pass\n",
        "lib/mail.py": "class MailService:\n    def send_receipt(self): pass\n",
    }
    _check_locations(
        sources,
        "Where does InvoiceBuilder select a formatter for the invoice? "
        "Where does OrderService submit the order? Where does MailService send the receipt?",
    )


def _check_locations(sources: dict[str, str], query: str) -> None:
    files = [_file(path, text) for path, text in sources.items()]
    catalog = from_files(
        "org",
        "code-one",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(commit=_SHA, status="fresh")
        ),
        include_links=True,
    )
    assert catalog
    read = Mock(return_value=sources)
    for local in (
        catalog,
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(read, expected_commit=_SHA),
    ):
        assert local
        assert local.shortlist(query, expected_commit=_SHA) == tuple(sources)
    read.assert_not_called()


@pytest.mark.parametrize(
    "claim",
    [
        "preserves the order of",
        "for the parcel orders",
        "in the parcel class orders",
        "for the parcel does not order",
        "in the parcel class can order",
        "does not order",
        "never orders",
        "always orders",
        "doesn't order",
        "groups and orders",
        "might not order",
        "also orders",
        "no longer orders",
        "does not sort",
        "always sorts",
        "does not reverse the order of",
        "groups and sorts",
        "uses sorted() on",
        "reorders",
        "rearranges",
        "is rearranging",
        "has rearranged",
        "can rearrange",
        "changes the ordering of",
        "formats and does not sort",
    ],
)
def test_an_unverified_sort_claim_cannot_use_the_class_filename(claim: str) -> None:
    files = [
        _file("lib/parcel.py", "class Parcel: pass\n"),
        _file("lib/other.py", "class Other: pass\n"),
    ]
    catalog = from_files(
        "org",
        "code-one",
        dict(files=files, total=2, truncated=False, as_of=dict(commit=_SHA, status="fresh")),
        include_links=True,
    )
    assert catalog
    target = "its labels" if "parcel" in claim else "the parcel labels"
    assert not catalog.shortlist(f"Which formatter {claim} {target}?", expected_commit=_SHA)
    _check(
        "class ParcelItem: pass\n",
        "After I round-trip a ParcelItem through repr(), its label_names have moved around. "
        f"Which formatter {claim} label_names?",
        rival="class Release:\n    def label_names(self): pass\n",
        reads=0,
    )


@pytest.mark.parametrize(
    "request_text",
    [
        "Where is the revision separated from the code?",
        "Which dot does the parser use to separate the revision?",
        "Which separators divide the code and revision?",
        "Where does the parser separate revision numbers?",
        "Which dots separate revisions?",
    ],
)
def test_an_unverified_split_cannot_select_by_filename(request_text: str) -> None:
    query = "My source archive's shipment code contains hyphens. " + request_text
    _check("class Other: pass\n", query, reads=0)
