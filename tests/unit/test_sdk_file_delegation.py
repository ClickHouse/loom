"""A reported input and a delegated failure must identify the same call."""

from __future__ import annotations

import pytest
from loom.file_catalog import from_files
from loom.file_delegation import delegated_error

_SHA = "a" * 40
_CALLER = """// AddBundle imports a manifest.
func (a *Archive) AddBundle(manifest []byte) {
    a.files, a.err = validate(manifest)
}
"""
_HELPER = """// validate validates a manifest.
func validate(data []byte) ([]string, error) {
    files, err := codec.Decode(data)
    if err != nil {
        return nil, err
    }
    return files, nil
}
"""
_REPORT = "My archive ends up in an error state when I give AddBundle a corrupt manifest."
_QUESTIONS = (
    "Where does import hand off manifest validation, and which helper returns the decoding error?"
)


def _catalog(caller=_CALLER, helper=_HELPER, *, linked=True):
    sources = {"archive.go": caller, "check.go": helper}
    files = []
    for path, source in sources.items():
        entry = path == "archive.go"
        name = source.split()[1]
        owner = caller.split("*")[1].split(")")[0] + "::" if entry else ""
        files.append(
            {
                "path": path,
                "indexed_commit": _SHA,
                "size_bytes": len(source.encode()),
                "loc": source.count("\n") + 1,
                "declarations": [
                    {
                        "qualified_name": "/.store::" + owner + name,
                        "name": name,
                        "kind": "function",
                        "tier": "treesitter",
                        "start_line": 2,
                        "end_line": source.count("\n"),
                    }
                ],
                "links": [[0, 1, 0, "calls"]] if linked and entry else [],
            }
        )
    catalog = from_files(
        "org",
        "code-store",
        {
            "files": files,
            "total": len(files),
            "truncated": False,
            "as_of": {"commit": _SHA, "status": "fresh", "stale": False},
        },
        include_links=True,
    )
    assert catalog
    return catalog, sources


@pytest.mark.parametrize(
    "report",
    [
        _REPORT,
        "Manifest sent to AddBundle leaves the archive in an error state.",
        "When I pass an invalid manifest to AddBundle, my archive enters a failed state.",
        "If Archive.AddBundle receives a malformed manifest, the archive fails.",
        "The archive fails when we send a bad manifest to Archive::AddBundle.",
        "When a corrupt manifest is sent to AddBundle, the archive goes into an error state.",
        "An empty manifest supplied to AddBundle puts the archive in a failure state.",
    ],
)
def test_recipient_and_receiver_are_checked_in_either_clause_order(report):
    query = f"{report} {_QUESTIONS}"
    catalog, sources = _catalog()
    reads = []

    def read(commit, paths):
        reads.append((commit, paths))
        return sources

    eager = catalog.with_sources(sources, expected_commit=_SHA)
    deferred = catalog.defer_sources(read, expected_commit=_SHA)
    assert eager and deferred
    assert not catalog.shortlist(query, expected_commit=_SHA)
    assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(sources)
    for client in eager, deferred:
        assert not client.shortlist(query, expected_commit="b" * 40)
        assert client.shortlist(query, expected_commit=_SHA) == tuple(sources)
    assert reads == [(_SHA, tuple(sources))]


@pytest.mark.parametrize(
    "question",
    [
        "Where does it delegate the validation of the manifest? Which function propagates a decode error?",
        "Where does import delegate manifest validation and what method returns the error from decoding?",
    ],
)
def test_the_two_requests_may_be_separate_questions(question):
    catalog, sources = _catalog()
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local
    assert local.shortlist(f"{_REPORT} {question}", expected_commit=_SHA) == tuple(sources)


def test_a_named_subject_can_supply_the_only_anchor():
    catalog, sources = _catalog()
    local = catalog.with_sources(sources, expected_commit=_SHA)
    query = "Where does Archive.AddBundle hand off validation of the bundle? Which helper returns the decoding failure?"
    assert local and local.shortlist(query, expected_commit=_SHA) == tuple(sources)


def test_a_second_operation_uses_the_entry_point_and_the_helpers_own_error():
    caller = """// StoreBlocks archives a segment.
func (d *Depot) StoreBlocks(segment []byte) {
    d.blocks, d.err = convert(segment)
}
"""
    helper = """// convert converts a segment.
func convert(data []byte) ([]byte, error) {
    blocks, err := cipher.Encrypt(data)
    if err != nil {
        return nil, err
    }
    return blocks, nil
}
"""
    catalog, sources = _catalog(caller, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    query = (
        "When I send a malformed segment to StoreBlocks, my depot fails. "
        "Where does it delegate segment conversion? Which function returns the encryption error?"
    )
    assert local and local.shortlist(query, expected_commit=_SHA) == tuple(sources)
    assert not local.shortlist(query.replace("encryption", "conversion"), expected_commit=_SHA)


@pytest.mark.parametrize(
    ("subject", "topic"),
    [
        ("manifest", "import"),
        ("byte", "manifest"),
        ("import", "archive"),
        ("import", "receipt"),
        ("import", "func"),
    ],
)
def test_a_receiver_result_or_other_role_cannot_supply_the_input(subject, topic):
    caller = _CALLER.replace("[]byte) {", "[]byte) *Receipt {").replace(
        "validate(manifest)", "validate(manifest)\n    return a.last"
    )
    catalog, sources = _catalog(caller)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    query = f"{_REPORT} {_QUESTIONS}".replace("manifest", topic).replace(
        "does import", f"does {subject}"
    )
    assert local and not local.shortlist(query, expected_commit=_SHA)


def test_documenting_a_return_value_does_not_make_it_an_input():
    caller = (
        _CALLER.replace("a manifest.", "a manifest and returns a receipt.")
        .replace("[]byte) {", "[]byte) *Receipt {")
        .replace("validate(manifest)", "validate(manifest)\n    return a.last")
    )
    catalog, sources = _catalog(caller)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    query = f"{_REPORT} {_QUESTIONS}"
    assert local and local.shortlist(query, expected_commit=_SHA) == tuple(sources)
    assert not local.shortlist(query.replace("manifest", "receipt"), expected_commit=_SHA)


def test_a_variadic_argument_can_forward_the_documented_input():
    caller = _CALLER.replace("manifest []byte", "values ...[]byte").replace(
        "validate(manifest)", "validate(values...)"
    )
    helper = _HELPER.replace("data []byte", "data ...[]byte").replace(
        "codec.Decode(data)", "codec.Decode(data[0])"
    )
    catalog, sources = _catalog(caller, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and local.shortlist(f"{_REPORT} {_QUESTIONS}", expected_commit=_SHA) == tuple(
        sources
    )


@pytest.mark.parametrize("params", ["manifest, certificate []byte", "certificate, manifest []byte"])
@pytest.mark.parametrize("actual", ["certificate", "manifest"])
def test_only_the_forwarded_parameter_can_establish_the_input(params, actual):
    caller = _CALLER.replace("manifest []byte", params).replace(
        "validate(manifest)", f"validate({actual})"
    )
    helper = _HELPER.replace("a manifest", f"a {actual}")
    catalog, sources = _catalog(caller, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local
    expected = tuple(sources) if actual == "manifest" else ()
    assert local.shortlist(f"{_REPORT} {_QUESTIONS}", expected_commit=_SHA) == expected


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("archive", "queue"),
        ("ends up in", "avoids"),
        ("an error state", "a ready state"),
        ("when I give", "unless I give"),
        ("when I give", "when I never give"),
        ("when I give", "after I retrieve from"),
        ("when I give", "when I take from"),
        ("when I give", "when I log SaveDraft and give"),
        ("AddBundle", "RemoveBundle"),
        ("AddBundle", "Queue.AddBundle"),
        ("AddBundle", "validate"),
        ("corrupt", "valid"),
        ("corrupt manifest", "corrupt payload"),
        ("corrupt manifest", "corrupt Manifest"),
        ("AddBundle", "addBundle"),
        ("corrupt manifest", "corrupt manifest or a retry"),
        ("corrupt manifest", "corrupt manifest while logging"),
    ],
)
def test_unrelated_reports_cannot_authorize_a_source_read(old, new):
    catalog, _ = _catalog()
    query = f"{_REPORT.replace(old, new)} {_QUESTIONS}"
    assert not catalog.source_paths_for(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("import", "billing"),
        ("import", "Import"),
        ("import", "SaveDraft"),
        ("import", "manifest"),
        ("import", "not import"),
        ("hand off", "avoid"),
        ("manifest validation", "manifest deletion"),
        ("manifest validation", "validation of the payload"),
        ("manifest validation", "manifest validation and caching"),
        ("which helper", "which caller"),
        ("returns", "ignores"),
        ("decoding", "encoding"),
        ("decoding", "validation"),
        ("the decoding error", "no decoding error"),
        ("the decoding error", "the decoding error after cleanup"),
    ],
)
def test_the_action_and_error_must_match_distinct_roles(old, new):
    catalog, sources = _catalog()
    local = catalog.with_sources(sources, expected_commit=_SHA)
    query = f"{_REPORT} {_QUESTIONS.replace(old, new)}"
    assert local and not local.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    "question",
    [
        "Where does import hand off manifest validation?",
        "Which helper returns the decoding error?",
        _QUESTIONS + " Where do the tests live?",
    ],
)
def test_a_report_cannot_supply_a_missing_request(question):
    catalog, _ = _catalog()
    assert delegated_error(catalog, f"{_REPORT} {question}") is None


@pytest.mark.parametrize("case", ["link", "operation", "return", "topic"])
def test_a_conditional_report_still_requires_source_evidence(case):
    caller = _CALLER.replace("manifest", "bundle") if case == "topic" else _CALLER
    helper = _HELPER.replace("codec.Decode", "codec.Encode") if case == "operation" else _HELPER
    if case == "return":
        helper = helper.replace("return nil, err", "return nil, nil")
    catalog, sources = _catalog(caller, helper, linked=case != "link")
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(f"{_REPORT} {_QUESTIONS}", expected_commit=_SHA)


@pytest.mark.parametrize("param", ["manifest", "data", "x"])
def test_an_object_the_caller_creates_cannot_substitute_for_input(param):
    caller = (
        _CALLER.replace("imports a manifest.", "creates a receipt from a manifest.")
        .replace("manifest []byte) {", f"{param} []byte) error {{")
        .replace(
            "a.files, a.err = validate(manifest)",
            f"a.receipt, a.err = validate({param})\n    return a.err",
        )
    )
    helper = _HELPER.replace("[]string", "*Receipt")
    catalog, sources = _catalog(caller, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    q = "My archive fails when I send a bad receipt to AddBundle. Where does it delegate receipt validation? Which helper propagates the decode error?"
    assert local and not local.shortlist(q, expected_commit=_SHA)


@pytest.mark.parametrize(
    "param,kind",
    [("m", "Manifest"), ("x", "*Manifest"), ("data", "[]forms.Manifest"), ("m, other", "Manifest")],
)
def test_a_forwarded_parameter_keeps_its_declared_type(param, kind):
    caller = (
        _CALLER.replace("imports a manifest.", "imports a bundle.")
        .replace("manifest []byte", param + " " + kind)
        .replace("validate(manifest)", "validate(" + param.split(",")[0] + ")")
    )
    catalog, sources = _catalog(caller, _HELPER.replace("data []byte", "data " + kind))
    local = catalog.with_sources(sources, expected_commit=_SHA)
    q = "Manifest sent to AddBundle leaves the archive in an error state. " + _QUESTIONS
    assert local and local.shortlist(q, expected_commit=_SHA) == tuple(sources)


def test_typed_parameters_must_reach_the_call_and_ignore_the_package_name():
    caller = _CALLER.replace("manifest []byte", "src receipt.Manifest, key Certificate").replace(
        "validate(manifest)", "validate(src)"
    )
    catalog, sources = _catalog(caller, _HELPER.replace("data []byte", "data receipt.Manifest"))
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local
    q = f"{_REPORT} {_QUESTIONS}"
    assert local.shortlist(q, expected_commit=_SHA) == tuple(sources)
    for wrong in ("receipt", "certificate"):
        assert not local.shortlist(q.replace("manifest", wrong), expected_commit=_SHA)


@pytest.mark.parametrize(
    "decl", ["var m Certificate", "var (\n            m Certificate\n        )"]
)
def test_a_local_declaration_cannot_borrow_the_outer_parameter_type(decl):
    caller = f"""// AddBundle imports a bundle.
func (a *Archive) AddBundle(m Manifest) {{
    if a.pending {{
        {decl}
        a.files, a.err = validate(m)
    }}
}}
"""
    helper = _HELPER.replace("data []byte", "data Certificate").replace(
        "a manifest", "a certificate"
    )
    catalog, sources = _catalog(caller, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(f"{_REPORT} {_QUESTIONS}", expected_commit=_SHA)


def test_a_created_value_in_the_caller_name_does_not_supply_an_input():
    caller = """// CreateReceipt creates a receipt from a manifest.
func (a *Archive) CreateReceipt(data []byte) error {
    a.receipt, a.err = validate(data)
    return a.err
}
"""
    catalog, sources = _catalog(caller, _HELPER.replace("[]string", "*Receipt"))
    local = catalog.with_sources(sources, expected_commit=_SHA)
    q = "My archive fails when I send a bad receipt to CreateReceipt. Where does it delegate receipt validation? Which helper propagates the decode error?"
    assert local and not local.shortlist(q, expected_commit=_SHA)

    question = "Where does CreateReceipt delegate receipt validation? Which helper propagates the decode error?"
    assert not local.shortlist(question, expected_commit=_SHA)


@pytest.mark.parametrize(
    "doc",
    [
        "converts a manifest into a regexp",
        "parses a manifest and returns a regexp",
        "accepts a manifest, converting it to a regex",
        "accepts a regex for the result of checking a manifest",
    ],
)
def test_a_documented_result_cannot_supply_a_pattern_input(doc):
    caller = f"""// ConvertRegexp {doc}.
func (a *Archive) ConvertRegexp(data []byte) error {{
    a.receipt, a.err = validate(data)
    return a.err
}}
"""
    catalog, sources = _catalog(caller, _HELPER.replace("[]string", "*regexp.Regexp"))
    eager = catalog.with_sources(sources, expected_commit=_SHA)
    lazy = catalog.defer_sources(lambda *_: sources, expected_commit=_SHA)
    q = "My archive fails when I send a bad pattern to ConvertRegexp. Where does it delegate pattern validation? Which helper propagates the decode error?"
    for local in (eager, lazy):
        assert local and not local.shortlist(q, expected_commit=_SHA)


@pytest.mark.parametrize(
    "doc",
    [
        "accepts a regex",
        "takes a list of key/value pairs, where the value has regex support",
        "receives a sequence of name/value pairs, where each value supports a regexp",
    ],
)
def test_a_documented_pattern_can_describe_an_input_element(doc):
    caller = f"""// CheckRegex {doc}.
func (a *Archive) CheckRegex(values ...string) error {{
    a.rules, a.err = validate(values...)
    return a.err
}}
"""
    helper = (
        _HELPER.replace("a manifest", "a pattern")
        .replace("data []byte", "data ...string")
        .replace("Decode(data)", "Decode(data[0])")
    )
    catalog, sources = _catalog(caller, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    q = "My archive fails when I send a bad pattern to CheckRegex. Where does it delegate pattern validation? Which helper propagates the decode error?"
    assert local and local.shortlist(q, expected_commit=_SHA) == tuple(sources)
