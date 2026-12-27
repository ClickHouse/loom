"""A literal response header identifies a writer, even when a filename names its input."""

from __future__ import annotations

import sys

import pytest
from loom.file_catalog import from_files

from server.code.domain.extract.lang_go import parse_go

_HEAD = "b" * 40
_ASK = (
    "The X-Enabled-Verbs header appears after we add PATCH. "
    "Which function combines verbs from buckets and sends that header?"
)
_INPUT = """package feed

type Bucket struct { Verbs []string }
type Store struct { buckets []Bucket }
"""
_WRITER = """package feed

import (
    "net/http"
    "strings"
)

func respond(s Store) http.HandlerFunc {
    return func(w http.ResponseWriter, req *http.Request) {
        verbs, err := gather(s)
        if err == nil {
            for _, verb := range verbs {
                if verb == http.MethodPatch {
                    w.Header().Set("X-Enabled-Verbs", strings.Join(verbs, ","))
                }
            }
        }
    }
}
"""
_COLLECT = """
func gather(s Store) ([]string, error) {
    var out []string
    for _, bucket := range s.buckets {
        out = append(out, bucket.Verbs...)
    }
    return out, nil
}
"""


def _catalog(writer=_WRITER, collect=_COLLECT, *, extra=None, stale=""):
    sources = {"bucket.go": _INPUT, "send.go": writer + collect, **(extra or {})}
    rows = []
    for path, source in sources.items():
        declarations = [
            dict(
                kind=d.kind,
                name=d.name,
                qualified_name=d.qualified_name,
                tier="treesitter",
                start_line=d.start_line,
                end_line=d.end_line + int(d.name == stale),
            )
            for d in parse_go(path, source.encode()).symbols
            if d.kind in ("function", "struct")
        ]
        rows.append(
            dict(
                path=path,
                indexed_commit=_HEAD,
                loc=source.count("\n") + 1,
                size_bytes=len(source.encode()),
                declarations=declarations,
            )
        )
    catalog = from_files(
        "org",
        "code-feed",
        dict(
            files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
        ),
    )
    assert catalog
    return catalog, sources


@pytest.mark.parametrize(
    "query",
    [
        _ASK,
        "Where do buckets set the x-enabled-verbs response header?",
        "Which file writes the X-Enabled-Verbs header when PATCH is enabled?",
    ],
)
def test_a_response_header_needs_a_write_in_an_indexed_function(query):
    catalog, sources = _catalog()
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
    reads = []

    def read(revision, paths):
        reads.append((revision, paths))
        return sources

    local = catalog.with_sources(sources, expected_commit=_HEAD)
    lazy = catalog.defer_sources(read, expected_commit=_HEAD)
    assert local and lazy
    for view in (local, lazy):
        assert not view.shortlist(query, expected_commit="a" * 40)
        assert view.shortlist(query, expected_commit=_HEAD) == ("send.go",)
    assert reads == [(_HEAD, tuple(sources))]


def test_a_plain_declaration_or_unrelated_filename_does_not_open_the_checkout():
    catalog, _ = _catalog()
    lazy = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected source read"), expected_commit=_HEAD
    )
    assert lazy
    assert lazy.shortlist("Where is Bucket defined?", expected_commit=_HEAD) == ("bucket.go",)
    assert lazy.shortlist("Which file holds bucket verbs?", expected_commit=_HEAD) == ("bucket.go",)


def test_an_optional_parser_cannot_trigger_a_cold_read_when_missing(monkeypatch):
    catalog, _ = _catalog()
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    assert not catalog.shortlist(_ASK, expected_commit=_HEAD)
    assert not catalog.source_paths_for(_ASK, expected_commit=_HEAD)


_DIRECT = """package feed

import "net/http"

func reply(out http.ResponseWriter, r *http.Request) {
    if r.Method == "PUT" {
        out.Header().Add("Retry-Window", "30")
    }
}
"""


def _choose(query=_ASK, **kwargs):
    catalog, sources = _catalog(**kwargs)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local
    return local.shortlist(query, expected_commit=_HEAD)


def test_a_direct_write_can_check_the_http_request_method():
    query = "Where do we add the retry-window response header for PUT?"
    assert _choose(query, writer=_DIRECT, collect="") == ("send.go",)
    assert _choose(query.replace("PUT", "put requests"), writer=_DIRECT, collect="") == ("send.go",)
    assert not _choose(query.replace("PUT", "POST"), writer=_DIRECT, collect="")


@pytest.mark.parametrize(
    "old,new",
    [
        ("after we add PATCH", "after we add POST"),
        ("X-Enabled-Verbs", "X-Enabled-Flags"),
        ("verbs from buckets", "flags from buckets"),
        ("verbs from buckets", "verbs from indexes"),
        ("and sends", "and never sends"),
        ("and sends", "and removes"),
        ("after we add", "before we add"),
        ("after we add", "after we disable"),
        ("that header", "the Retry-Window header"),
        ("that header", "that header and updates the cache"),
        ("that header", "that header without a match"),
        ("that header", "that header in the tests"),
        ("that header", "that header? Where is the callback defined"),
    ],
)
def test_each_requested_role_needs_matching_source_evidence(old, new):
    assert not _choose(_ASK.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("http.MethodPatch", "http.MethodPost"),
        ("verb == http.MethodPatch", "verb != http.MethodPatch"),
        ("if err == nil", "if err != nil"),
        ("range verbs", "range other"),
        ("Join(verbs", "Join(other"),
        ("if verb ==", "if other =="),
        ("w.Header()", "other.Header()"),
        ("http.ResponseWriter", "other.ResponseWriter"),
        ('"net/http"', '"example/http" // "net/http"'),
        ('"strings"', '"example/strings"'),
        ('"X-Enabled-Verbs"', '"X-Enabled-Flags"'),
        ("w.Header().Set", "w.Header().Get"),
        ("w.Header().Set", "// w.Header().Set"),
        ("w.Header().Set", "w := other\n                    w.Header().Set"),
        ("if err == nil", "if verbs := other; err == nil"),
        ("gather(s)", "other(s)"),
    ],
)
def test_the_write_must_use_the_list_checked_by_the_positive_branch(old, new):
    assert not _choose(writer=_WRITER.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("return out", "return nil"),
        ("range s.buckets", "range s.streams"),
        ("out = append", "other = append"),
        ("append(out", "append(other"),
        ("bucket.Verbs...", "other.Verbs..."),
        ("out = append", "continue\n        out = append"),
        ("out = append", "// out = append"),
    ],
)
def test_the_named_collection_must_feed_the_returned_slice(old, new):
    assert not _choose(collect=_COLLECT.replace(old, new))


def test_a_collection_in_another_file_cannot_be_claimed_by_the_writer():
    assert not _choose(collect="", extra={"gather.go": "package feed\n" + _COLLECT})
    assert _choose(
        "Which file sets the X-Enabled-Verbs header?",
        collect="",
        extra={"gather.go": "package feed\n" + _COLLECT},
    ) == ("send.go",)


@pytest.mark.parametrize("name", ["respond", "gather"])
def test_both_declarations_need_their_indexed_span(name):
    assert not _choose(stale=name)


def test_a_different_writer_can_set_the_same_header_under_another_condition():
    rival = _DIRECT.replace("Retry-Window", "x-enabled-verbs")
    assert not _choose(extra={"retry.go": rival})


def test_a_read_in_another_file_does_not_compete_with_the_writer():
    reader = _DIRECT.replace('.Add("Retry-Window", "30")', '.Get("X-Enabled-Verbs")')
    assert _choose(extra={"retry.go": reader}) == ("send.go",)


def test_reported_method_and_guard_are_separate_and_the_guard_checks_the_collected_methods():
    collect = _COLLECT.replace(
        "out = append(out, bucket.Verbs...)",
        """if len(bucket.Verbs) > 0 {
            methods, err := bucket.Methods()
            if err != nil { return nil, err }
            out = append(out, methods...)
        }""",
    )
    extra = {
        "access.go": "package feed\nfunc (b Bucket) Methods() ([]string, error) { return b.Verbs, nil }\n"
    }
    query = (
        "A GET response carries X-Enabled-Verbs if PATCH is enabled. "
        "Where do we gather verbs across buckets and write the header?"
    )
    assert _choose(query, collect=collect, extra=extra) == ("send.go",)
    assert not _choose(
        query, collect=collect.replace("bucket.Methods", "other.Methods"), extra=extra
    )
    assert not _choose(query.replace("PATCH", "POST"), collect=collect, extra=extra)


@pytest.mark.parametrize(
    "query",
    [
        "Which function sets the low-level header?",
        "The client sets the X-Enabled-Verbs header. Which function sends the payload?",
        "Which function sends the X-Enabled-Verbs request header?",
    ],
)
def test_unrelated_hyphenated_phrases_and_other_actions_do_not_open_source(query):
    catalog, _ = _catalog()
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)


def test_a_commented_write_is_not_a_competing_handler():
    comment = '// out.Header().Set("X-Enabled-Verbs", "old")\n'
    assert _choose(writer=_WRITER + comment) == ("send.go",)


@pytest.mark.parametrize(
    "condition",
    [
        "when PATCH is disabled",
        "after PATCH is removed",
        "if PATCH is unsupported",
        "once we drop PATCH",
        "with PATCH disabled",
        "following PATCH removal",
        "until PATCH is enabled",
    ],
)
def test_unsupported_method_conditions_do_not_trigger_a_read(condition):
    query = _ASK.replace("after we add PATCH", condition)
    catalog, _ = _catalog()
    lazy = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected source read"), expected_commit=_HEAD
    )
    assert lazy
    assert not _choose(query)
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)
    assert not lazy.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("spelling", ['"net/http"', "`net/http`"])
def test_an_aliased_response_writer_can_compete_with_the_indexed_writer(spelling):
    rival = _DIRECT.replace("Retry-Window", "X-Enabled-Verbs").replace("http.", "h.")
    rival = rival.replace('"net/http"', f"h {spelling}")
    assert not _choose("Which file sets the X-Enabled-Verbs header?", extra={"retry.go": rival})


@pytest.mark.parametrize("binding", ["out :=", "var out =", "out ="])
def test_a_write_to_a_rebound_writer_cannot_prove_a_response_header(binding):
    code = _DIRECT.replace('import "net/http"', 'import "net/http"\nimport "net/http/httptest"')
    code = code.replace("out.Header()", f"{binding} httptest.NewRecorder()\n        out.Header()")
    assert not _choose("Which function sends the Retry-Window header?", writer=code, collect="")


@pytest.mark.parametrize("binding", ["bucket :=", "var bucket =", "bucket ="])
def test_a_shadowed_loop_element_cannot_prove_the_collection(binding):
    code = _COLLECT.replace(
        "out = append(out, bucket.Verbs...)",
        f"""if len(bucket.Verbs) > 0 {{
            {binding} Bucket{{}}
            out = append(out, bucket.Verbs...)
        }}""",
    )
    assert not _choose(collect=code)


def test_request_method_checks_need_the_original_request():
    code = _DIRECT.replace("if r.Method", "r = &http.Request{}\n    if r.Method")
    assert not _choose(
        "Which file writes the Retry-Window header on PUT requests?", writer=code, collect=""
    )


@pytest.mark.parametrize(
    "qualification",
    [
        "for POST requests when PUT is enabled",
        "for PUT requests when PUT is enabled",
        "when PUT is enabled",
        "for post requests",
        "for PROPFIND requests",
        "for custom requests",
        "for put requests when POST is registered",
    ],
)
def test_the_request_method_cannot_prove_registration_or_another_method(qualification):
    query = f"Which function sends the Retry-Window header {qualification}?"
    assert not _choose(query, writer=_DIRECT, collect="")


def test_a_registered_method_does_not_identify_the_request_method():
    assert not _choose("Which function sends the X-Enabled-Verbs header for PATCH requests?")


@pytest.mark.parametrize(
    "old,new",
    [
        ("respond(s Store)", "respond(s Store, gather func(Store) ([]string, error))"),
        (
            "return func(w",
            "gather := func(Store) ([]string, error) { return []string{http.MethodGet}, nil }\n    return func(w",
        ),
        ("return func(w", "var gather = other\n    return func(w"),
        ("return func(w", "type gather []string\n    return func(w"),
        ("return func(w", "strings := custom\n    return func(w"),
        ("return func(w", "return func(gather func(Store) ([]string, error), w"),
    ],
)
def test_the_enclosing_function_cannot_rebind_the_collector_or_joiner(old, new):
    assert not _choose(writer=_WRITER.replace(old, new))


@pytest.mark.parametrize("change", ['r.Method = "POST"', "*r = http.Request{}", "rewrite(r)"])
def test_the_request_must_reach_the_method_check_unchanged(change):
    code = _DIRECT.replace("if r.Method", f"{change}\n    if r.Method")
    assert not _choose(
        "Which function sends the Retry-Window header for PUT requests?", writer=code, collect=""
    )


_OUTGOING = """package feed
import "net/http"

func prepareRequest(r *http.Request) {
    r.Header.Set("Retry-Window", "30")
}
"""


def test_request_write_keeps_its_own_file_in_the_presence_of_a_response():
    catalog, sources = _catalog(writer=_DIRECT, collect="", extra={"client.go": _OUTGOING})
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD)
    assert local and lazy
    query = "Which file sets the Retry-Window header in the request?"
    for view in (local, lazy):
        assert view.shortlist(query, expected_commit=_HEAD) == ("client.go",)


@pytest.mark.parametrize(
    "suffix",
    [
        "to the outgoing request",
        "in the request",
        "on the client",
        "in a request to the upstream server",
        "for requests from the browser",
    ],
)
def test_response_dispatch_does_not_intercept_request_intent(suffix):
    from loom.file_headers import response_header

    catalog, _ = _catalog(writer=_DIRECT, collect="", extra={"client.go": _OUTGOING})
    assert not response_header(
        "Which function adds the Retry-Window header " + suffix + "?", catalog
    )
