"""Choose the decoder only for the input and mode that its caller reads."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files
from loom.file_query_values import query_request

from server.code.domain.extract.lang_go import parse_go

_REV = "c" * 40
_REPORT = "With Board.Scores I receive id=%x0&id=17&id=21. "
_ACTION = "Which function ignores malformed encodings and returns the first valid entry?"
_PUBLIC = """package stats

type Board struct { rules []*Rule }

func (b *Board) Scores(field string) error {
    return b.install(field, scoreMode)
}

func (b *Board) Names(field string) error {
    return b.install(field, nameMode)
}

func (b *Board) install(field string, mode int) error {
    rule, err := compile(field, mode)
    if err != nil { return err }
    b.rules = append(b.rules, rule)
    return nil
}
"""
_INTERNAL = """package stats

import (
    "net/http"
    "net/url"
    "strings"
)

const scoreMode = 1
const nameMode = 2

type Rule struct {
    field string
    mode int
}

func compile(field string, kind int) (*Rule, error) {
    return &Rule{field: field, mode: kind}, nil
}

func compare(s string) bool { return s != "" }

func (r *Rule) Compare(req *http.Request) bool {
    return compare(r.input(req))
}

func (r *Rule) input(req *http.Request) string {
    if r.mode != scoreMode { return "" }
    found, ok := read(req.URL.RawQuery, r.field)
    if ok { return found }
    return ""
}

func read(raw, wanted string) (string, bool) {
    for _, pair := range strings.Split(raw, "&") {
        left, right, _ := strings.Cut(pair, "=")
        name, e := url.QueryUnescape(left)
        if e != nil { continue }
        if name != wanted { continue }
        result, e := url.QueryUnescape(right)
        if e != nil { continue }
        return result, true
    }
    return "", false
}
"""


def _catalog(
    public: str = _PUBLIC,
    internal: str = _INTERNAL,
    *,
    extra: str = "",
    old: str = "",
    linked: bool = True,
) -> tuple[FileCatalog, dict[str, str]]:
    data = {"board.go": public, "reading.go": internal}
    if extra:
        data["more.go"] = extra
    rows: list[dict[str, Any]] = []
    indices: dict[str, tuple[int, int]] = {}
    for i, (path, source) in enumerate(data.items()):
        declarations: list[dict[str, object]] = []
        for d in parse_go(path, source.encode()).symbols:
            if d.kind not in ("struct", "function"):
                continue
            indices.setdefault(d.name, (i, len(declarations)))
            declarations.append(
                dict(
                    name=d.name,
                    qualified_name=d.qualified_name,
                    kind=d.kind,
                    tier="treesitter",
                    start_line=d.start_line,
                    end_line=d.end_line + int(d.name == old),
                )
            )
        rows.append(
            dict(
                path=path,
                indexed_commit=_REV,
                size_bytes=len(source.encode()),
                loc=source.count("\n") + 1,
                declarations=declarations,
                links=[],
            )
        )
    if linked:
        for name in ("install", "apply"):
            if name in indices:
                i, n = indices[name]
                rows[i]["links"].append([n, *indices["compile"], "calls"])
    cat = from_files(
        "org",
        "code-example",
        dict(files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_REV)),
        include_links=True,
        extension=".go",
    )
    assert cat
    return cat, data


def _check(query=_REPORT + _ACTION, *, answer=(), read=True, **kwargs):
    cat, data = _catalog(**kwargs)
    reads: list[tuple[str, tuple[str, ...]]] = []

    def load(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((commit, paths))
        return data

    lazy = cat.defer_sources(load, expected_commit=_REV)
    local = cat.with_sources(data, expected_commit=_REV)
    assert local and lazy
    assert not cat.shortlist(query, expected_commit=_REV)
    assert cat.source_paths_for(query, expected_commit=_REV) == (tuple(data) if read else ())
    for catalog in (local, lazy):
        assert not catalog.shortlist(query, expected_commit="a" * 40)
        assert catalog.shortlist(query, expected_commit=_REV) == answer
    assert reads == ([(cat.commit, tuple(data))] if read else [])


@pytest.mark.parametrize(
    "query",
    [
        _REPORT + _ACTION,
        _REPORT + "Where does it pick the first decodable parameter?",
        _REPORT + "Which file skips invalid query values?",
        _REPORT + "Where is the first usable entry returned after dropping broken escapes?",
        "Board.Scores received p=%&p=a%20b. Where are broken escapes discarded and the first valid field picked for comparing?",
        "I used Board.Scores with size=%1&size=8. Which file drops invalid values before choosing the first good entry?",
    ],
)
def test_the_decoder_skips_failures_and_returns_an_accepted_value(query):
    _check(query, answer=("reading.go",))


@pytest.mark.parametrize(
    "method",
    ["Board.Scores (in Go)", 'Board.Scores("id") configured', 'Board.Scores("id") (on startup)'],
)
def test_qualified_registrations_allow_incidental_prose(method):
    _check(_REPORT.replace("Board.Scores", method) + _ACTION, answer=("reading.go",))


@pytest.mark.parametrize(
    "report",
    [
        "Board.Scores skips the invalid entry in",
        'Board.Scores("id") ignores malformed values in',
        "Board.Scores dropped the first bad parameter in",
        "Board.Scores ignored invalid entries in",
        "The broken escape is skipped by Board.Scores in",
        "With Board.Scores the invalid entries are ignored in",
    ],
)
def test_the_method_can_skip_bad_input(report):
    _check(
        f"{report} id=%x0&id=17&id=21. Which function returns the first valid entry?",
        answer=("reading.go",),
    )


@pytest.mark.parametrize(
    "report",
    [
        "I skipped the call to Board.Scores for",
        "Our board ignores Board.Scores for",
        'Board.Scores("id") was ignored for',
        "Board.Scores gets silently skipped for",
        "I configured Board.Scores but skipped it for",
        "Board.Scores is skipped on malformed input in",
        "I skip Board.Scores even though it ignores bad entries in",
    ],
)
def test_skipping_the_method_excludes_its_decoder(report):
    _check(
        f"{report} id=%x0&id=17&id=21. Which function returns the first valid entry?", read=False
    )


@pytest.mark.parametrize(
    "method",
    [
        "Board.Scores(id)",
        "Board.Scores (id)",
        'Board.Scores("size") configured',
        'Board.Scores("id") and Board.Names',
        'Board.Scores("id"',
        'Board.Scores("id")()',
    ],
)
def test_unverified_or_conflicting_qualified_calls_abstain(method):
    _check(_REPORT.replace("Board.Scores", method) + _ACTION, read=False)


def test_grouped_parameters_require_more_than_one_argument():
    public = _PUBLIC.replace("Scores(field string)", "Scores(field, extra string)")
    _check(
        'I use Scores("id") with ?id=%qx&id=3. Which file skips invalid parameters?', public=public
    )


@pytest.mark.parametrize(
    "change",
    [
        ("%x0", "%20"),
        ("id=%x0", "x=%x0"),
        ("id=%x0", "id%xx=3"),
        ("17&id=21", "%aa%Q0"),
        ("17&id=21", "17&size=21"),
        ("id=%x0&id=17", "id=17&id=%x0"),
        ("first", "last"),
        ("valid", "invalid"),
        ("ignores", "keeps"),
        ("returns", "logs"),
        ("returns", "never returns"),
        ("ignores malformed encodings", "ignores malformed checksums"),
        ("Which function", "Which test"),
        ("Which function", "Where is Board.Names and which function"),
        ("Board.Scores", "Board.Missing"),
        ("Board.Scores", "Scores"),
        ("Board.Scores", "without Board.Scores"),
        ("With Board.Scores", "I didn't enable Board.Scores"),
    ],
)
def test_irrelevant_examples_and_other_operations_do_not_read_sources(change):
    _check((_REPORT + _ACTION).replace(*change), read=False)


def test_only_the_registered_mode_reaches_the_decoder():
    _check(_REPORT.replace("Board.Scores", "Board.Names") + _ACTION)
    _check(_REPORT + _ACTION.replace("entry?", "entry for sorting?"))
    _check(linked=False, read=False)


@pytest.mark.parametrize(
    "change",
    [
        ('"net/url"', '"other/url"'),
        ("strings.Split(raw", "strings.Split(other"),
        ('Cut(pair, "=")', 'Cut(pair, ":")'),
        ("if name != wanted", "if name == wanted"),
        ("QueryUnescape(right)", "QueryUnescape(left)"),
        ("if e != nil", "if e == nil"),
        ("if e != nil", "if other != nil"),
        ("{ continue }", '{ return "", false }'),
        ("return result, true", "return name, true"),
        ("return result, true", "return result, false"),
        ("return result, true", "if false { return result, true }"),
        ("read(req.URL.RawQuery", "read(req.URL.Path"),
        ("if ok", "if !ok"),
        ("return found", "return r.field"),
        ("mode: kind", "mode: nameMode"),
        ("mode: kind", "mode: 1"),
        ("field: field", 'field: "fixed"'),
        ("input(req *http.Request)", "input(req *OtherRequest)"),
        ("read(raw, wanted string)", "read(raw, wanted string, extra int)"),
        ("r.mode !=", "r.mode =="),
    ],
)
def test_the_input_guard_and_return_agree(change):
    _check(internal=_INTERNAL.replace(*change))


@pytest.mark.parametrize("name", ["Scores", "install", "compile", "Rule", "input", "read"])
def test_stale_declaration_ranges_abstain(name):
    _check(old=name)


@pytest.mark.parametrize(
    "change",
    [
        ("b.install(field, scoreMode)", "b.install(field, nameMode)"),
        ("b.install(field, scoreMode)", "other.install(field, scoreMode)"),
        ("compile(field, mode)", "compile(field, nameMode)"),
        ("b.rules = append(b.rules, rule)", "_ = rule"),
        (
            "return b.install(field, scoreMode)",
            "b.install(field, scoreMode); b.rules = nil; return nil",
        ),
        ("rule, err :=", 'field = "other"; rule, err :='),
        ("rule, err :=", 'if mode == scoreMode { field = "x" }; rule, err :='),
        ("rule, err :=", "mode = nameMode; rule, err :="),
        ("b.install(field, scoreMode)", 'b.install(field + ".other", scoreMode)'),
        ("compile(field, mode)", 'compile("fixed", mode)'),
        ("b.install(field, scoreMode)", 'b.install("fixed", scoreMode)'),
        (
            "return b.install(field, scoreMode)",
            "if false { return b.install(field, scoreMode) }; return nil",
        ),
        (
            "return b.install(field, scoreMode)",
            "scoreMode := nameMode; return b.install(field, scoreMode)",
        ),
        ("return b.install(field, scoreMode)", "return nil; return b.install(field, scoreMode)"),
    ],
)
def test_nearby_calls_do_not_prove_a_registration(change):
    _check(public=_PUBLIC.replace(*change))


def test_a_second_decoder_cannot_be_ranked_by_prose():
    other = 'package stats\nimport "net/url"\n' + _INTERNAL[_INTERNAL.index("func read") :]
    _check(extra=other.replace("func read(", "func readMore("))
    _check(
        extra="package stats\n// QueryUnescape can continue here\nfunc other() {}\n",
        answer=("reading.go",),
    )


def test_a_named_purpose_needs_the_operation_that_uses_the_returned_value():
    _check(
        _REPORT + _ACTION.replace("entry?", "entry for comparing?"),
        internal=_INTERNAL.replace("return compare(", "return log("),
    )


def test_a_parameter_list_can_register_each_input_in_a_loop():
    public = _PUBLIC.replace(
        "Scores(field string) error {\n    return b.install(field, scoreMode)",
        """Scores(fields ...string) error {
    n := len(fields)
    for i := 0; i < n; i++ {
        if err := b.install(fields[i], scoreMode); err != nil { return err }
    }
    return nil""",
    )
    _check(public=public, answer=("reading.go",))
    _check(public=public.replace("n := len(fields)", "n := 0"))


def _byte_reader():
    source = _INTERNAL.replace('"strings"', '"bytes"')
    head, tail = source.split("    for _, pair", 1)
    tail = tail[tail.index("        name, e") :]
    return (
        head
        + """    stream := []byte(raw)
    for len(stream) > 0 {
        left := stream
        if pos := bytes.IndexAny(left, "&"); pos >= 0 {
            left, stream = left[:pos], left[pos+1:]
        } else {
            stream = stream[:0]
        }
        var right []byte
        if at := bytes.IndexByte(left, '='); at >= 0 {
            left, right = left[:at], left[at+1:]
        }
"""
        + tail.replace("Unescape(left)", "Unescape(string(left))").replace(
            "Unescape(right)", "Unescape(string(right))"
        )
    )


def test_a_byte_scanner_advances_to_the_suffix_and_uses_the_selected_pair():
    data = _byte_reader()
    _check(internal=data, answer=("reading.go",))
    _check(internal=data.replace("left", "stream"))
    _check(internal=data.replace("pos+1:", "pos:"))
    _check(internal=data.replace('left, "&"', 'left, ";"'))
    _check(internal=data.replace("at+1:", "pos+1:"))
    _check(internal=data.replace("string(right)", "string(stream)"))


def test_the_optional_grammar_is_required_before_reading_the_checkout(monkeypatch):
    cat, data = _catalog()
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    query = _REPORT + _ACTION
    assert not cat.source_paths_for(query, expected_commit=_REV)
    local = cat.with_sources(data, expected_commit=_REV)
    assert local and not local.shortlist(query, expected_commit=_REV)


def test_a_saved_selector_can_be_packed_with_a_second_field():
    public = _PUBLIC.replace(
        "b.install(field, scoreMode)", 'b.install(field + "=" + "1", scoreMode)'
    )
    internal = _INTERNAL.replace(
        "return &Rule{field: field", "initial := field; return &Rule{field: initial"
    ).replace(
        "found, ok := read(req.URL.RawQuery, r.field)",
        'item := strings.SplitN(r.field, "=", 2)[0]; found, ok := read(req.URL.RawQuery, item)',
    )
    _check(public=public, internal=internal, answer=("reading.go",))
    _check(public=public, internal=internal.replace("[0]", "[1]"))
    _check(public=public, internal=internal.replace("initial := field", 'initial := "fixed"'))


_EXAMPLE = (
    'Our board calls Scores("level", "9"). With ?level=%4&level=9&level=3, '
    "where does the comparer decide which entry to select if the first field has an invalid encoding?"
)
_PAIRS = _PUBLIC.replace(
    "Scores(field string) error {\n    return b.install(field, scoreMode)",
    """Scores(fields ...string) error {
    n := len(fields)
    if n%2 != 0 { return nil }
    for i := 0; i < n; i += 2 {
        if err := b.install(fields[i]+"="+fields[i+1], scoreMode); err != nil { return err }
    }
    return nil""",
)
_PACKED = _INTERNAL.replace(
    "found, ok := read(req.URL.RawQuery, r.field)",
    'key := strings.SplitN(r.field, "=", 2)[0]; found, ok := read(req.URL.RawQuery, key)',
)
_OTHER = """package stats
type Chart struct {}
func (c *Chart) Scores(fields ...string) error { return nil }
"""


def test_concrete_call_must_agree_with_the_parameter_and_registered_mode():
    _check(_EXAMPLE, public=_PAIRS, internal=_PACKED, extra=_OTHER, answer=("reading.go",))
    _check(
        'I use Scores("id") with ?id=%qx&id=3. Which file skips invalid parameters?',
        answer=("reading.go",),
    )
    _check(_EXAMPLE)
    _check(_EXAMPLE.replace(', "9"', ""), public=_PAIRS, internal=_PACKED)
    _check(_EXAMPLE, public=_PAIRS.replace("...string", "[]string"), internal=_PACKED)
    _check(_EXAMPLE, public=_PAIRS.replace("fields[i+1]", "fields[i]"), internal=_PACKED)
    _check(_EXAMPLE, public=_PAIRS.replace("scoreMode", "nameMode"), internal=_PACKED)
    _check(_EXAMPLE.replace("comparer", "sorter"), public=_PAIRS, internal=_PACKED)
    _check(
        _EXAMPLE.replace("Our board calls", "I call"),
        public=_PAIRS,
        internal=_PACKED,
        extra=_OTHER,
        read=False,
    )


@pytest.mark.parametrize("verb", ["skips", "ignores", "dropped", "discards"])
def test_a_qualified_call_cannot_override_the_reported_exclusion(verb):
    query = _EXAMPLE.replace("calls Scores", f"{verb} Board.Scores")
    _check(query, public=_PAIRS, internal=_PACKED, extra=_OTHER, read=False)


def test_parenthetical_exclusions_are_not_incidental_prose():
    query = _REPORT.replace("Board.Scores", 'Board.Scores("id") (is skipped)') + _ACTION
    _check(query, read=False)


def test_compare_the_first_decoded_value_to_the_literal_once():
    query = _REPORT.replace("Board.Scores", 'Board.Scores("id", "17")') + _ACTION
    for value in ("%31%37", "1%37"):
        _check(
            query.replace("id=17", "id=" + value),
            public=_PAIRS,
            internal=_PACKED,
            answer=("reading.go",),
        )
    for value in ("%31%38", "%31%3x", "%2531%2537", "%31+%37"):
        _check(query.replace("id=17", "id=" + value), public=_PAIRS, internal=_PACKED, read=False)


@pytest.mark.parametrize(
    "change",
    [
        ('"level"', '"size"'),
        ('"level"', '"Level"'),
        ('"9"', '"3"'),
        ('"9"', '"missing"'),
        ("?level", "?size"),
        ("%4&", "%41&"),
        ("board", "chart"),
        ("calls", "never calls"),
        ("calls", "skips"),
        ("calls", "ignores"),
        ("calls", 'calls Names("level") and'),
        ("calls", "does not call"),
        ("Scores", "Unknown"),
        ("which entry", "which test"),
        ("select", "log"),
        ("first", "second"),
        ("invalid encoding", "invalid checksum"),
        ("invalid encoding?", "invalid encoding and why?"),
    ],
)
def test_conflicting_examples_and_other_questions_do_not_load_source(change):
    _check(_EXAMPLE.replace(*change), public=_PAIRS, internal=_PACKED, read=False)


def test_decoding_the_key_must_not_replace_the_remaining_value():
    source = _INTERNAL.replace("name, e :=", "right, e :=").replace("if name !=", "if right !=")
    _check(internal=source)
    _check(
        internal=source.replace("right, e :=", "left, e :=").replace("if right !=", "if left !="),
        answer=("reading.go",),
    )


@pytest.mark.parametrize(
    "step",
    [
        "if mode == scoreMode { return nil }",
        "mode++",
        "b = &Board{}",
        "changed := &mode; *changed = nameMode",
        'if mode == 1 { field = "other" }',
        'if mode == scoreAlias { field = "other" }',
        "if mode != nameMode { return nil }",
        "if mode == scoreMode { panic(mode) }",
    ],
)
def test_registration_cannot_exit_or_change_receiver_mode_or_key(step):
    _check(
        public=_PUBLIC.replace("rule, err :=", step + "; rule, err :="),
        internal=_INTERNAL + "\nconst scoreAlias = scoreMode\n",
    )


@pytest.mark.parametrize(
    "step",
    [
        'if field == "id" { return nil, http.ErrAbortHandler }',
        'key := field; if key == "id" { return nil, http.ErrAbortHandler }',
        "if kind == scoreMode { return nil, http.ErrAbortHandler }",
        "if kind != nameMode { return nil, http.ErrAbortHandler }",
        "if kind == 1 { panic(kind) }",
        "other := kind; if other == scoreMode { return nil, http.ErrAbortHandler }",
        "reject := kind == scoreMode; if reject { return nil, http.ErrAbortHandler }",
        "kind++",
        "kind--",
        "ptr := &kind; *ptr = nameMode",
        'ptr := &field; *ptr = "fixed"',
    ],
)
def test_constructor_must_accept_and_keep_the_selected_mode(step):
    _check(internal=_INTERNAL.replace("return &Rule", step + "; return &Rule"))


def test_only_distinct_members_of_one_constant_sequence_can_prepare_another_mode():
    source = _INTERNAL.replace(
        "const scoreMode = 1\nconst nameMode = 2",
        "const (\n    nameMode int = iota\n    scoreMode\n)",
    )
    public = _PUBLIC.replace(
        "rule, err :=", 'if mode == nameMode { field = "other" }; rule, err :='
    )
    _check(internal=source, public=public, answer=("reading.go",))
    _check(internal=source.replace("    scoreMode\n", "    scoreMode = nameMode\n"), public=public)
    _check(internal=source, public=public.replace("mode == nameMode", "mode == 1"))
    _check(internal=source, public=public, extra="package stats\nconst iota = 1\n")
    _check(
        internal=source,
        public=public.replace("mode int) error", "mode int, nameMode int) error")
        .replace("install(field, scoreMode)", "install(field, scoreMode, scoreMode)")
        .replace("install(field, nameMode)", "install(field, nameMode, nameMode)"),
    )
    _check(
        internal=source, public=public.replace("if mode ==", "nameMode := scoreMode; if mode ==")
    )


def test_a_registration_cannot_return_before_the_named_call():
    _check(
        public=_PUBLIC.replace(
            "return b.install(field, scoreMode)",
            "if scoreMode == 1 { return nil }; return b.install(field, scoreMode)",
        )
    )


_REPEATED = "A query key occurs twice, but the first entry contains a broken percent encoding. "
_CHECKED = "Where does board comparing ignore invalid entries and return the first usable value?"


@pytest.mark.parametrize(
    "report, action",
    [
        (_REPEATED, _CHECKED),
        (
            "The query parameter is repeated and the first value has an invalid percent escape. ",
            "Where does the board comparing skip bad values and take the first one it can decode?",
        ),
        (
            "A URL query field appears twice and its first value has a malformed percent escape. ",
            "Where does Board comparing discard broken encodings before choosing the first good entry?",
        ),
    ],
)
def test_a_report_can_describe_the_receiver_and_decoding_stage(report, action):
    _check(report + action, answer=("reading.go",))


@pytest.mark.parametrize(
    "query",
    [
        _REPEATED.replace("twice", "once") + _CHECKED,
        _REPEATED.replace("first", "second") + _CHECKED,
        _REPEATED.replace("query", "header") + _CHECKED,
        _REPEATED.replace("percent", "Unicode") + _CHECKED,
        _REPEATED + _CHECKED.replace("board ", ""),
        _REPEATED + _CHECKED.replace("board", "scoreboard"),
        _REPEATED + _CHECKED.replace("invalid", "empty"),
        _REPEATED + _CHECKED.replace("first", "last"),
        _REPEATED + _CHECKED.replace("and", "or"),
        _REPEATED + _CHECKED.replace("and", "after"),
        _REPEATED + _CHECKED.replace("ignore invalid entries and ", ""),
        _REPEATED + _CHECKED.replace("?", " in the tests?"),
        "Ignore the reader. " + _REPEATED + _CHECKED,
    ],
)
def test_other_inputs_and_unverified_stages_cannot_identify_a_decoder(query):
    catalog, sources = _catalog()
    assert query_request(query, catalog, cold=True) is None
    checked = catalog.with_sources(sources, expected_commit=_REV)
    assert checked and not checked.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "options",
    [
        dict(internal=_INTERNAL.replace("return compare(", "return selectValue(")),
        dict(internal=_INTERNAL.replace("return result, true", "return name, true")),
        dict(
            public=_PUBLIC.replace(
                "return b.install(field, scoreMode)", "return b.install(field, nameMode)"
            )
        ),
        dict(
            public=_PUBLIC.replace(
                "return b.install(field, nameMode)", "return b.install(field, scoreMode)"
            )
        ),
        dict(old="read"),
    ],
)
def test_a_described_input_needs_one_checked_registration_and_reader(options):
    _check(_REPEATED + _CHECKED, **options)


def test_a_described_input_needs_a_link_on_the_named_receiver():
    catalog, sources = _catalog(linked=False)
    checked = catalog.with_sources(sources, expected_commit=_REV)
    assert checked
    for article in ("", "the "):
        question = _REPEATED + _CHECKED.replace("board", article + "board")
        assert query_request(question, catalog, cold=True) is None
        assert not catalog.shortlist(question, expected_commit=_REV)
        assert not checked.shortlist(question, expected_commit=_REV)


_SECOND = """
func (b *Board) More(field string) error {
    return b.install(field, scoreMode)
}
"""


@pytest.mark.parametrize("stale", ["", "More"])
@pytest.mark.parametrize("other_file", [True, False])
def test_a_competing_registration_counts_anywhere_in_the_package(
    stale: str, other_file: bool
) -> None:
    options = (
        {"extra": "package stats\n" + _SECOND} if other_file else {"public": _PUBLIC + _SECOND}
    )
    _check(_REPEATED + _CHECKED, old=stale, **options)
    _check(old=stale, answer=("reading.go",), **options)


def test_a_similarly_named_receiver_is_not_evidence_for_the_exported_type() -> None:
    extra = 'package stats\ntype board struct{}\nfunc (b *board) Compare() string { return "" }\n'
    _check(_REPEATED + _CHECKED, extra=extra, read=False)
    _check(_REPEATED + _CHECKED.replace("board", "Board"), extra=extra, answer=("reading.go",))


@pytest.mark.parametrize(
    "options",
    [
        dict(linked=False),
        dict(old="read"),
        dict(internal=_INTERNAL.replace("return result, true", "return name, true")),
    ],
)
def test_a_comment_and_string_cannot_replace_a_missing_decoding_proof(
    options: dict[str, Any],
) -> None:
    extra = (
        "package stats\n// "
        + _REPEATED
        + '\nfunc (b *Board) Compare() string { return "ignore invalid entries and return the first usable value" }\n'
    )
    _check(_REPEATED + _CHECKED, extra=extra, read=options.get("linked", True), **options)
    # A package outside the parser budget cannot use the lexical match either.
    _check(_REPEATED + _CHECKED, extra=extra + " " * (128 * 1024), read=False, **options)


@pytest.mark.parametrize("binding", ["alias", "nameMode"])
def test_an_indirect_mode_can_compete_with_a_receiver_registration(binding: str) -> None:
    public = _PUBLIC.replace(
        "return b.install(field, nameMode)",
        f"{binding} := scoreMode; return b.install(field, {binding})",
    )
    _check(_REPEATED + _CHECKED, public=public)


def test_the_name_of_a_mode_does_not_establish_its_value() -> None:
    _check(_REPEATED + _CHECKED, internal=_INTERNAL.replace("nameMode = 2", "nameMode = 1"))


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_another_helper_cannot_restore_a_unique_receiver_choice(count: int) -> None:
    bridge = _PUBLIC[_PUBLIC.index("func (b *Board) install") :].replace("install", "apply")
    api = _SECOND.replace("install", "apply")
    public = _PUBLIC + bridge + "".join(api.replace("More", f"More{i}") for i in range(count))
    _check(_REPEATED + _CHECKED, public=public, answer=() if count else ("reading.go",))
    _check(public=public, answer=("reading.go",))


@pytest.mark.parametrize("variant", ["stale", "elsewhere", "indirect", "unindexed"])
def test_unknown_calls_to_a_second_helper_still_compete(variant: str) -> None:
    bridge = _PUBLIC[_PUBLIC.index("func (b *Board) install") :].replace("install", "apply")
    api = _SECOND.replace("install", "apply")
    if variant == "indirect":
        api = api.replace(
            "return b.apply(field, scoreMode)", "mode := scoreMode; return b.apply(field, mode)"
        )
    if variant == "unindexed":
        bridge = bridge.replace("apply", "forward")
        api = api.replace("apply", "forward")
    elsewhere = variant == "elsewhere"
    options = dict(
        public=_PUBLIC + bridge + ("" if elsewhere else api),
        old="More" if variant == "stale" else "",
        extra="package stats\n" + api if elsewhere else "",
    )
    _check(_REPEATED + _CHECKED, **options)
    _check(answer=("reading.go",), **options)


def test_another_registration_can_use_many_distinct_constant_modes() -> None:
    internal = _INTERNAL + "".join(f"\nconst different{i} = {i + 3}\n" for i in range(64))
    public = (
        _PUBLIC
        + "\nfunc batch(b *Board) {\n"
        + "".join(f'    b.install("other", different{i})\n' for i in range(64))
        + "}\n"
    )
    _check(_REPEATED + _CHECKED, internal=internal, public=public, answer=("reading.go",))
    shadowed = public.replace(
        "func batch(b *Board) {", "func batch(b *Board) {\n    different63 := scoreMode"
    )
    _check(_REPEATED + _CHECKED, internal=internal, public=shadowed)


@pytest.mark.parametrize("placement", ["here", "elsewhere", "stale"])
@pytest.mark.parametrize("other", ["literal", "constructor", "new"])
def test_direct_construction_competes_with_the_registration(placement: str, other: str) -> None:
    rule = "&Rule{field: field, mode: scoreMode}"
    block = _SECOND.replace(
        "return b.install(field, scoreMode)", f"b.rules = append(b.rules, {rule}); return nil"
    )
    if other == "constructor":
        block = (
            block.replace(rule, "build(field, scoreMode)")
            + "func build(field string, kind int) *Rule { return &Rule{field: field, mode: kind} }\n"
        )
    if other == "new":
        block = block.replace(rule, "r").replace(
            "b.rules =", "r := new(Rule); r.field = field; r.mode = scoreMode; b.rules ="
        )
    options = dict(
        public=_PUBLIC if placement == "elsewhere" else _PUBLIC + block,
        old="More" if placement == "stale" else "",
        extra="package stats\n" + block if placement == "elsewhere" else "",
    )
    _check(_REPEATED + _CHECKED, **options)
    _check(answer=("reading.go",), **options)


@pytest.mark.parametrize(
    "body",
    [
        "b.rules = []*Rule{{field: field, mode: scoreMode}}",
        "b.rules = append(b.rules, []*Rule{{field: field, mode: scoreMode}, {field: field, mode: nameMode}}...)",
        "r := *b.rules[0]; r.mode = scoreMode; b.rules = append(b.rules, &r)",
        "pick := scoreMode; r := *b.rules[0]; r.mode = pick; b.rules = append(b.rules, &r)",
    ],
)
def test_a_literal_or_copy_can_register_the_same_mode_without_a_constructor(body: str) -> None:
    block = _SECOND.replace("return b.install(field, scoreMode)", body + "; return nil")
    _check(_REPEATED + _CHECKED, public=_PUBLIC + block)
    _check(_REPEATED + _CHECKED, public=_PUBLIC + block, old="More")
    _check(_REPEATED + _CHECKED, extra="package stats\n" + block)
    _check(answer=("reading.go",), public=_PUBLIC + block)
