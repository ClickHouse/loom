"""A delimiter lookup alone cannot identify where a value gets matched."""

import pytest
from loom.file_catalog import from_files

_HEAD = "d" * 40
_PATH = "filter.go"
_SOURCE = """package filters

import (
    "regexp"
    "strings"
)

type pathMatcher struct {
    pattern *regexp.Regexp
    ignorePathExtension bool
}

func (m *pathMatcher) Accepts(path string) bool {
    if m.ignorePathExtension {
        // Look for a separator.
        if pos := strings.Index(path, "."); pos >= 0 {
            path = path[:pos]
        }
    }
    return m.pattern.MatchString(path)
}
"""
_ASK = "Where does the matcher strip the extension before testing the path?"


_STEM = """
func (m *pathMatcher) Stem(s string) string {
    if !m.pattern.MatchString(s) {
        return ""
    }
    if i := strings.LastIndex(s, "."); i >= 0 {
        s = s[:i]
    }
    return s
}
"""


def _files(source=_SOURCE, tier="treesitter", extra="", *, owner="pathMatcher"):
    sources = {_PATH: source, "other.go": extra or "package filters\n"}
    rows = []
    for path, text in sources.items():
        declarations = []
        body, stem, _ = text.partition(f"\nfunc (m *{owner}) Stem(")
        lines = body.splitlines()
        if f"type {owner}" in text:
            struct_end = lines.index("}") + 1
            for name, kind, start, end in [
                (owner, "struct", 8, struct_end),
                ("Accepts", "function", struct_end + 2, len(lines)),
            ]:
                qualified = "filters::" + owner + ("::Accepts" if kind == "function" else "")
                declarations.append(
                    dict(
                        name=name,
                        kind=kind,
                        qualified_name=qualified,
                        tier=tier,
                        start_line=start,
                        end_line=end,
                    )
                )
        if stem:
            declarations.append(
                dict(
                    name="Stem",
                    kind="function",
                    qualified_name=f"filters::{owner}::Stem",
                    tier=tier,
                    start_line=len(lines) + 2,
                    end_line=len(text.splitlines()),
                )
            )
        rows.append(
            dict(
                path=path,
                loc=text.count("\n") + 1,
                size_bytes=len(text.encode()),
                indexed_commit=_HEAD,
                declarations=declarations,
            )
        )
    reply = dict(
        files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
    )
    catalog = from_files("org", "code-app", reply, extension=".go")
    assert catalog is not None
    return catalog, sources


@pytest.mark.parametrize(
    "q",
    [
        _ASK,
        _ASK.replace("testing", "checking"),
        "When the path has an extension, it matches. " + _ASK,
        "Which file removes the extension from the path before matching the path?",
        "Where is the extension dropped before matching the path?",
        "A path has an extension. Where does it trim the extension before testing the path?",
    ],
)
def test_match_uses_the_same_shortened_value(q):
    catalog, sources = _files()
    assert not catalog.shortlist(q, expected_commit=_HEAD)
    assert catalog.source_paths_for(q, expected_commit=_HEAD) == tuple(sources)
    local = catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD)
    assert local is not None
    assert not local.shortlist(q, expected_commit="a" * 40)
    assert local.shortlist(q, expected_commit=_HEAD) == (_PATH,)


@pytest.mark.parametrize(
    "old,new",
    [
        ('"strings"', 'strings "other/package"'),
        ("import (", "var block = ("),
        ('"regexp"', 'regexp "other/package"'),
        ("pattern *regexp.Regexp", "pattern *custom.Regex"),
        ("ignorePathExtension bool", "ignorePathExtension int"),
        ("path string", "other string"),
        ("if m.ignorePathExtension", "if m.stripRevision"),
        ("if m.ignorePathExtension", "if !m.ignorePathExtension"),
        ("pos >= 0", "pos == -1"),
        ("pos >= 0", "other >= 0"),
        ("path[:pos]", "path[pos:]"),
        ("path[:pos]", "path[:n]"),
        ("path[:pos]", "title[:pos]"),
        ("path = path", "path := path"),
        ("Index(path", "Index(label"),
        ('Index(path, ".")', "Index(path, delimiter)"),
        ("MatchString(path)", "MatchString(other)"),
        ("return m.pattern", "path = other; return m.pattern"),
        ("return m.pattern.MatchString(path)", 'return m.pattern.FindString(path) != ""'),
        ("// Look for a separator.", "strings := fake"),
        ("if m.ignorePathExtension", "/* if m.ignorePathExtension"),
        ("// Look for a separator.", "// raw " + chr(96)),
    ],
)
def test_a_different_operation_or_unsupported_syntax_cannot_prove_the_slice(old, new):
    assert old in _SOURCE
    catalog, sources = _files(_SOURCE.replace(old, new))
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local is not None
    assert not local.shortlist(_ASK, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "q",
    [
        _ASK.replace("extension", "prefix"),
        _ASK.replace("extension", "extension from the label"),
        _ASK.replace("path", "label"),
        _ASK.replace("before", "after"),
        _ASK.replace("strip", "add"),
        _ASK.replace("strip", "not strip"),
        _ASK.replace("matcher", "other matcher"),
        _ASK.replace("matcher", "test matcher"),
        _ASK.replace("strip", "validate and strip"),
        _ASK.replace("strip", "have to strip"),
        _ASK.replace("strip", "only strip"),
        _ASK.replace("matcher", "path"),
        _ASK.replace("matcher", "writer"),
        "An invoice has an extension. " + _ASK,
        "The path has an extension and a tag. " + _ASK,
        "Where is the test for removing an extension before matching the path?",
    ],
)
def test_a_matching_suffix_does_not_answer_an_unrelated_question(q):
    catalog, sources = _files()
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local is not None
    assert not local.shortlist(q, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "changes", [dict(tier="scip"), dict(extra=_SOURCE), dict(extra="// remove path extension here")]
)
def test_a_slice_needs_one_unambiguous_owner(changes):
    catalog, sources = _files(**changes)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local is not None
    assert not local.shortlist(_ASK, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "Which file removes the fragment before matching the address?",
        "Where does the code remove the fragment before matching the address?",
    ],
)
def test_an_unrelated_slice_preserves_the_supported_source_answer(query):
    other = """package filters

// Remove the fragment before matching the address.
func accept(address string, pattern *regexp.Regexp) bool {
    address = strings.Split(address, "#")[0]
    return pattern.MatchString(address)
}
"""
    catalog, sources = _files(extra=other)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == ("other.go",)


def test_a_matching_comment_cannot_choose_between_two_owners_of_the_same_slice():
    query = "Which file removes the extension before matching the path?"
    source = _SOURCE.replace(
        "Look for a separator.", "Remove the extension before matching the path."
    )
    catalog, sources = _files(source, extra=_SOURCE)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "prefix,tail",
    [
        ("if m.ignorePathExtension { return false }", ""),
        ('path = "fixture"', ""),
        ("if false {", "    }\n    return false\n"),
        ("_ = func() bool {", "    }\n    return false\n"),
    ],
)
def test_the_slice_must_use_the_method_input_and_return_directly(prefix, tail):
    source = _SOURCE.replace("    if m.", "    " + prefix + "\n    if m.", 1)
    source = source.removesuffix("}\n") + tail + "}\n"
    catalog, sources = _files(source)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_ASK, expected_commit=_HEAD)


_DISPATCH = (
    _SOURCE.partition("func (m")[0].replace(
        "    pattern *regexp", "    kind matchKind\n    pattern *regexp"
    )
    + """func (m *pathMatcher) Accepts(input *service.Request, ctx *Context) bool {
    if m.kind == matchPath {
        path := readPath(input)
        if m.ignorePathExtension {
            if pos := strings.LastIndex(path, "."); pos != -1 {
                path = path[:pos]
            }
        }
        return m.pattern.MatchString(path)
    }
    return false
}
"""
)


def test_the_first_dispatch_branch_can_extract_the_value_from_an_argument():
    catalog, sources = _files(_DISPATCH)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(_ASK, expected_commit=_HEAD) == (_PATH,)


_CONDITIONAL = (
    "If my path pattern omits the extension, a request that includes one still matches. "
    "Where does the path matcher remove the extension before checking the path?"
)


@pytest.mark.parametrize(
    "query",
    [
        _CONDITIONAL,
        "When the path matcher ignores the extension, a request with an extension matches. " + _ASK,
        "When the path matcher ignores the extension, a request with an extension matches even though the pattern lacks an extension. "
        + _ASK,
        "When the path has an extension, a request with an extension matches even though the pattern lacks the extension. "
        + _ASK,
        "When the path has an extension, a request with an extension matches. " + _ASK,
        "The path matcher accepts a request with an extension even though the pattern lacks "
        "an extension. " + _ASK,
        _CONDITIONAL.replace("includes one", "contains an extension").replace(
            "checking", "testing"
        ),
        _CONDITIONAL.replace("that includes one", "with one").replace("checking", "matching"),
        "The path matcher accepts a request with an extension even though the pattern has none. "
        "Where does it strip the extension before testing the path?",
    ],
)
def test_the_report_and_the_requested_slice_agree(query):
    catalog, sources = _files(_DISPATCH)
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
    eager = catalog.with_sources(sources, expected_commit=_HEAD)
    deferred = catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD)
    for local in (eager, deferred):
        assert local and local.shortlist(query, expected_commit=_HEAD) == (_PATH,)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    "condition,ok",
    [
        ("lacks an extension", True),
        ("has none", True),
        ("omits the extension", True),
        ("lacks a fragment", False),
        ("lacks a tag", False),
        ("omits a fragment", False),
        ("lacks an extension and a tag", False),
    ],
)
def test_a_contrast_cannot_name_a_different_missing_part(first, condition, ok):
    report = (
        "The path matcher accepts a request with an extension even though the pattern "
        + condition
        + "."
    )
    q = " ".join((_ASK, report) if first else (report, _ASK))
    catalog, sources = _files(_DISPATCH)
    for local in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert local and local.shortlist(q, expected_commit=_HEAD) == ((_PATH,) if ok else ())


@pytest.mark.parametrize(
    "report",
    [
        "When the path has an extension, a request with one matches.",
        "When the path input omits the extension, a request with an extension matches.",
        "When the path matcher lacks the extension, a request with an extension matches.",
    ],
)
def test_matching_words_cannot_supply_a_missing_condition_or_operand(report):
    source = _DISPATCH.replace("    if m.kind", "    // omits, lacks\n    if m.kind")
    catalog, sources = _files(source)
    query = report + " " + _ASK
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)
    eager = catalog.with_sources(sources, expected_commit=_HEAD)
    assert eager and not eager.shortlist(query, expected_commit=_HEAD)


def test_a_token_can_carry_the_same_checksum_its_reference_lacks():
    source = (
        _SOURCE.replace("path", "token")
        .replace("PathExtension", "TokenChecksum")
        .replace("pattern", "reference")
    )
    catalog, sources = _files(source, owner="tokenMatcher")
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    query = (
        "When the token reference lacks a checksum, a token with a checksum still matches. "
        "Where does the token matcher drop the checksum before matching the token?"
    )
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_PATH,)


@pytest.mark.parametrize(
    "old,new",
    [
        ("path pattern", "address pattern"),
        ("path pattern", "path template"),
        ("path pattern", "path input"),
        ("path pattern", "private path pattern"),
        ("omits the extension", "omits the fragment"),
        ("omits the extension", "omits one"),
        ("omits", "includes"),
        ("a request", "an invoice"),
        ("a request", "a file"),
        ("a request", "a matcher"),
        ("a request", "a pattern"),
        ("a request", "a service"),
        ("a request", "a signed request"),
        ("includes one", "includes a fragment"),
        ("includes one", "omits one"),
        ("includes one", "includes one or more"),
        ("includes one", "includes one and logs it"),
        ("still matches", "never matches"),
        ("still matches", "still fails"),
        ("the path matcher", "the token matcher"),
        ("the path matcher", "it"),
        ("remove the extension", "remove the fragment"),
        ("remove", "not remove"),
        ("checking the path", "checking the label"),
        ("before checking", "before logging and checking"),
    ],
)
def test_a_contrast_must_explain_the_same_operation_and_all_named_operands(old, new):
    catalog, sources = _files(_DISPATCH)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert old in _CONDITIONAL
    assert local and not local.shortlist(_CONDITIONAL.replace(old, new), expected_commit=_HEAD)


def test_a_reference_and_an_incoming_value_are_not_interchangeable():
    catalog, sources = _files(_DISPATCH)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    swapped = _CONDITIONAL.replace("path pattern", "path request").replace("a request", "a pattern")
    assert local and not local.shortlist(swapped, expected_commit=_HEAD)


def test_a_named_request_needs_source_support():
    catalog, sources = _files()
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_CONDITIONAL, expected_commit=_HEAD)


@pytest.mark.parametrize("other", [_DISPATCH, "// extension"])
def test_a_contrast_cannot_break_a_tie(other):
    catalog, sources = _files(_DISPATCH, extra=other)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_CONDITIONAL, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "old,new",
    [
        ("if m.kind == matchPath", "if false"),
        ("if m.kind == matchPath", "if other.kind == matchPath"),
        ("if m.kind == matchPath", "if m.kind == matchOther"),
        ("path := readPath(input)", "path := readOther(input)"),
        ("path := readPath(input)", 'path := "fixture"'),
        ("path := readPath(input)", "path := readPath(other)"),
        ("path := readPath(input)", "path := readPath(input)\n        path = other"),
        ("path := readPath(input)", "path := readPath(input)\n        return false"),
    ],
)
def test_an_unverified_branch_or_setup_cannot_establish_the_match(old, new):
    catalog, sources = _files(_DISPATCH.replace(old, new))
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_ASK, expected_commit=_HEAD)


def test_the_receiver_cannot_shadow_the_delimiter_package():
    source = _SOURCE.replace("func (m *pathMatcher)", "func (strings *pathMatcher)").replace(
        " m.", " strings."
    )
    catalog, sources = _files(source)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local is not None
    assert not local.shortlist(_ASK, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "Before checking the path, where does the matcher remove the extension?",
        "Find where the extension is removed from the path before it is matched.",
        "Locate the code that trims the extension before matching the path.",
        "Where’s the extension stripped from the path before matching it?",
        "A request with an extension still matches when my path pattern doesn't include the extension. "
        "Where does the path matcher drop the extension before matching the path?",
        "My path pattern has no extension, but a request with one still matches. "
        "Before matching the path, which file removes the extension?",
    ],
)
def test_ordered_removal_keeps_the_input_and_removed_part(query):
    catalog, sources = _files(_DISPATCH)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
    for local in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert local and local.shortlist(query, expected_commit=_HEAD) == (_PATH,)
        assert not local.shortlist(query.replace("extension", "fragment"), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "After checking the path, where does the matcher remove the extension?",
        "Before checking the path, where does the matcher keep the extension?",
        "Before checking the path, where doesn't the matcher remove the extension?",
        "Before checking the path, where does the writer remove the extension?",
        "Before checking the path, where does the matcher remove the extension from the address?",
        "Find the path extension. " + _ASK,
        "Find where the path is removed from the extension before it is matched.",
        "Locate the test that trims the extension before matching the path.",
        "Where's the extension stripped from the path before logging and matching it?",
        "A request with an extension still matches when the path pattern lacks a tag. " + _ASK,
        "My path pattern has no extension, but a request without one still matches. " + _ASK,
        "My path pattern has no extension, but a request with one does not match. " + _ASK,
        "My path pattern has no extension, but a private request with one still matches. " + _ASK,
    ],
)
def test_only_the_reference_may_lack_the_suffix(query):
    catalog, sources = _files(_DISPATCH)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


_OPPOSED = "How does a request with an extension match a path pattern without one?"
_STEP = "Where does the path matcher drop the extension before it compares the path?"


@pytest.mark.parametrize(
    "case",
    [
        _OPPOSED,
        _OPPOSED.replace("How", "Why"),
        _OPPOSED.replace("a request", "the request").replace("one", "the extension"),
        _OPPOSED.replace("with an extension", "that has the extension").replace(
            "without one", "that lacks an extension"
        ),
    ],
)
@pytest.mark.parametrize(
    "action",
    [
        _STEP,
        _STEP.replace("compares", "checks"),
        _STEP.replace("it compares", "comparing"),
        _ASK,
    ],
)
@pytest.mark.parametrize("first", [True, False])
def test_a_question_explaining_a_match_needs_the_same_suffix(case, action, first):
    catalog, sources = _files(_DISPATCH)
    q = " ".join([action, case] if first else [case, action])
    assert catalog.source_paths_for(q, expected_commit=_HEAD)
    local = catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD)
    assert local and local.shortlist(q, expected_commit=_HEAD) == (_PATH,)


@pytest.mark.parametrize(
    "a,b",
    [
        ("request with", "request without"),
        ("with an extension", "with a stem"),
        ("without one", "with one"),
        ("path pattern", "query pattern"),
        ("without one", "without a prefix"),
        ("request with", "customer with"),
        ("it compares", "it never compares"),
        ("it compares", "it overwrites"),
        ("the path?", "the query?"),
        ("before", "after"),
        ("the extension before", "the path before"),
        ("drop", "not drop"),
        ("match a", "fail to match a"),
        ("extension match", "extension and a header match"),
        ("one?", "one in tests?"),
    ],
)
def test_an_inconsistent_removal_must_go_back_to_search(a, b):
    catalog, sources = _files(_DISPATCH)
    q = _OPPOSED + " " + _STEP
    assert a in q
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(q.replace(a, b), expected_commit=_HEAD)


_OBSERVATION = (
    "A request with an extension matches my path pattern even though I left the extension "
    "out of the pattern."
)
_COMPARISON = "Where in the path matcher does the extension get removed before the comparison?"


@pytest.mark.parametrize(
    "query",
    [
        _OBSERVATION + " " + _COMPARISON,
        _COMPARISON + " " + _OBSERVATION,
        _OBSERVATION + " " + _STEP,
        _OBSERVATION.replace(" even though I", ", but we").replace("matches", "still matches")
        + " Before the match, where in the path matcher is the extension dropped?",
    ],
)
def test_the_named_matcher_compares_the_value_from_the_observation(query):
    catalog, sources = _files(_DISPATCH)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
    for local in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert local and local.shortlist(query, expected_commit=_HEAD) == (_PATH,)


def test_a_different_matcher_can_compare_a_shortened_token():
    source = (
        _SOURCE.replace("path", "token")
        .replace("PathExtension", "TokenChecksum")
        .replace("pattern", "reference")
    )
    catalog, sources = _files(source, owner="tokenMatcher")
    query = (
        "A token that contains a checksum matches our token reference though we left the "
        "checksum out of our token reference. Where in the token matcher does the checksum "
        "get stripped from the token before the comparison?"
    )
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_PATH,)


@pytest.mark.parametrize(
    "old,new",
    [
        ("request with", "request without"),
        ("request with", "pattern with"),
        ("with an extension", "with a fragment"),
        ("matches", "never matches"),
        ("my path pattern", "my address pattern"),
        ("my path pattern", "my path matcher"),
        ("pattern", "template"),
        ("I left", "I never left"),
        ("left the extension", "left the fragment"),
        ("left the extension", "left one"),
        ("request with an extension", "request with one"),
        ("out of the pattern", "out of the request"),
        ("out of the pattern", "out of the address pattern"),
        ("out of the pattern", "out of the pattern and the path"),
        ("path matcher", "address matcher"),
        ("path matcher", "path writer"),
        ("does the", "is the"),
        ("get removed", "is removed"),
        ("extension get", "tag get"),
        ("get removed", "not get removed"),
        ("get removed", "get removed from the pattern"),
        ("before", "after"),
        ("the comparison", "the second comparison"),
        ("the comparison", "matching the address"),
        ("the comparison", "the comparison and logging"),
    ],
)
def test_the_comparison_cannot_change_operands_or_order(old, new):
    catalog, sources = _files(_DISPATCH)
    query = _OBSERVATION + " " + _COMPARISON
    assert old in query
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(query.replace(old, new), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "change",
    [
        ("extension out", "fragment out"),
        ("the pattern.", "the request."),
        ("I left the extension", "I took a fragment"),
    ],
)
def test_an_explicit_match_does_not_override_a_conflicting_omission(change):
    catalog, sources = _files(_DISPATCH)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    query = _OBSERVATION.replace(*change) + " " + _ASK
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "changes",
    [
        dict(source=_SOURCE),
        dict(extra=_DISPATCH),
        dict(source=_DISPATCH.replace("[:pos]", "[pos:]")),
    ],
)
def test_the_report_cannot_establish_the_matched_value_without_a_unique_site(changes):
    catalog, sources = _files(**({"source": _DISPATCH} | changes))
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVATION + " " + _COMPARISON, expected_commit=_HEAD)


_AFTER = _COMPARISON.replace("before", "after")
_REVERSED = (
    "Where does the matcher remove the path from the extension before matching the extension?"
)


@pytest.mark.parametrize(
    "question",
    [
        _AFTER,
        "After the match, where in the path matcher is the extension dropped?",
        _COMPARISON.replace("removed", "removed from the pattern"),
        _COMPARISON.replace("removed", "removed from the reference"),
        _REVERSED,
    ],
)
def test_a_split_matcher_cannot_reverse_the_slice_or_its_input(question):
    catalog, sources = _files(_DISPATCH, extra='package filters\n\nimport "strings"\n' + _STEM)
    assert not catalog.shortlist(question, expected_commit=_HEAD)
    for view in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert view and not view.shortlist(question, expected_commit=_HEAD)


def test_a_matcher_can_remove_the_same_part_before_and_after_in_one_file():
    catalog, sources = _files(_DISPATCH + _STEM)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(_AFTER, expected_commit=_HEAD) == (_PATH,)


@pytest.mark.parametrize(
    "question",
    [
        _COMPARISON,
        _ASK,
        _OBSERVATION.replace("even though", "after") + " " + _COMPARISON,
        "Where is the path matcher that removes an extension?",
    ],
)
def test_a_split_matcher_keeps_supported_and_unrelated_requests(question):
    catalog, sources = _files(_DISPATCH, extra='package filters\n\nimport "strings"\n' + _STEM)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(question, expected_commit=_HEAD) == (_PATH,)


def test_a_different_matcher_also_checks_which_part_is_removed():
    source = (
        _DISPATCH.replace("path", "token")
        .replace("PathExtension", "TokenChecksum")
        .replace("matchPath", "matchToken")
        .replace("readPath", "readToken")
    )
    catalog, sources = _files(source, owner="tokenMatcher")
    question = _REVERSED.replace("path", "token").replace("extension", "checksum")
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(question, expected_commit=_HEAD)
    assert local.shortlist(
        _ASK.replace("path", "token").replace("extension", "checksum"), expected_commit=_HEAD
    ) == (_PATH,)


@pytest.mark.parametrize(
    "query",
    [
        "Which file removes the extension from the path after matching the path?",
        "Where does the matcher remove the extension after matching the path?",
    ],
)
@pytest.mark.parametrize("operation", ["MatchString(s)", "Match([]byte(s))"])
def test_another_method_can_compare_before_removal_without_the_same_spelling(query, operation):
    catalog, sources = _files(_DISPATCH + _STEM.replace("MatchString(s)", operation))
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    for view in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert view and view.shortlist(query, expected_commit=_HEAD) == (_PATH,)


def test_a_comment_is_not_a_second_method():
    source = _DISPATCH.replace(
        "path := readPath(input)",
        "// MatchString is called once.\n        path := readPath(input)",
    )
    catalog, sources = _files(source, extra='package filters\n\nimport "strings"\n' + _STEM)
    assert not catalog.shortlist(_REVERSED, expected_commit=_HEAD)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_REVERSED, expected_commit=_HEAD)


@pytest.mark.parametrize("operation", ["MatchString(path)", "Match([]byte(path))"])
@pytest.mark.parametrize(
    "question",
    [
        "Which file removes the extension from the path after matching the path?",
        "Where does the matcher remove the extension after matching the path?",
    ],
)
def test_a_later_branch_can_match_before_removal(operation, question):
    suffix = """    path := readPath(input)
    if !m.pattern.MatchString(path) {
        return false
    }
    if pos := strings.LastIndex(path, "."); pos != -1 {
        path = path[:pos]
    }
    return path != ""
}
"""
    source = _DISPATCH.partition("    return false\n}")[0] + suffix.replace(
        "MatchString(path)", operation
    )
    catalog, sources = _files(source)
    assert not catalog.shortlist(question, expected_commit=_HEAD)
    for view in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert view and view.shortlist(question, expected_commit=_HEAD) == (_PATH,)
        assert view.shortlist(_ASK, expected_commit=_HEAD) == (_PATH,)


_INCOMING = (
    "Our path pattern lacks an extension, but a request with one matches. "
    "Could you point out where the matcher trims the extension from the request path "
    "before testing it?"
)


@pytest.mark.parametrize(
    "old,new,ok",
    [
        ("point out", "show me", True),
        ("testing it", "checking it", True),
        ("testing it", "comparing the path", True),
        ("trims the extension", "trims the fragment", False),
        ("request path", "input path", False),
        ("request path", "pattern path", False),
        ("request path", "request label", False),
        ("request path", "path request", False),
        ("request with", "input with", False),
        ("trims", "never trims", False),
        ("before", "after", False),
        ("testing it", "testing the request", False),
    ],
)
def test_a_qualified_value_must_come_from_the_reported_input(old, new, ok):
    catalog, sources = _files(_DISPATCH)
    query = _INCOMING.replace(old, new)
    assert old in _INCOMING
    for local in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert local and local.shortlist(query, expected_commit=_HEAD) == ((_PATH,) if ok else ())


@pytest.mark.parametrize(
    "parameter,argument,ok",
    [
        ("other *service.Response", "other", False),
        ("other *request.Response", "other", False),
        ("other *service.Response", "input", True),
        ("request *service.Message", "request", True),
    ],
)
def test_the_qualified_value_comes_from_the_actual_extraction_argument(parameter, argument, ok):
    source = _DISPATCH.replace("ctx *Context", parameter).replace(
        "readPath(input)", f"readPath({argument})"
    )
    catalog, sources = _files(source)
    for local in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert local and local.shortlist(_INCOMING, expected_commit=_HEAD) == (
            (_PATH,) if ok else ()
        )
        assert local.shortlist(_ASK, expected_commit=_HEAD) == (_PATH,)
