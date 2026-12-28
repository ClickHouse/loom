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
        "Sending a malformed manifest to Archive.AddBundle leaves my archive in a failed state.",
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


@pytest.mark.parametrize(
    "question",
    [
        "Which helper returns the error from decoding? Where does AddBundle hand off manifest validation?",
        "Where is the validation of the manifest delegated by AddBundle? Which helper returns a decode error?",
        "Find where AddBundle delegates manifest validation and identify the helper returning the decoding failure.",
        "Locate the helper that propagates the decoding error. Show where AddBundle hands off manifest validation.",
        "Where's manifest validation handed off by AddBundle? What function returns the decoding error?",
        "Could you find where AddBundle hands off manifest validation? Please identify the function returning a decoding error.",
        "Show us where AddBundle delegates manifest validation. Which helper returns the decoding error?",
        "Which function propagates the error when decoding fails? Where is manifest validation handed off by AddBundle?",
    ],
)
def test_each_request_names_one_side_of_the_same_call(question):
    catalog, sources = _catalog()
    query = "I pass a malformed manifest to AddBundle, so my archive fails. " + question
    assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(sources)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and local.shortlist(query, expected_commit=_SHA) == tuple(sources)
        assert not local.shortlist(query.replace("decod", "encod"), expected_commit=_SHA)


_DELIVERY = (
    "Passing a corrupt manifest to AddBundle puts my archive in an error state. "
    "Show me where import hands off the validation of the manifest and which helper "
    "returns the error when decoding fails."
)


@pytest.mark.parametrize(("sink", "accepted"), [("a.err", True), ("other.err", False)])
def test_the_failed_operation_must_supply_the_reported_receivers_error(sink, accepted):
    catalog, sources = _catalog(_CALLER.replace("a.err", sink))
    assert catalog.source_paths_for(_DELIVERY, expected_commit=_SHA) == tuple(sources)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local
        expected = tuple(sources) if accepted else ()
        assert local.shortlist(_DELIVERY, expected_commit=_SHA) == expected
        for word in ("encoding", "validation"):
            assert not local.shortlist(_DELIVERY.replace("decoding", word), expected_commit=_SHA)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("to AddBundle", "from AddBundle"),
        ("my archive", "my queue"),
        ("corrupt manifest", "corrupt certificate"),
        ("Show me where", "Show me why"),
        ("hands off", "never hands off"),
        ("when decoding fails", "when decoding succeeds"),
        ("when decoding fails", "unless decoding fails"),
        ("when decoding fails", "when decoding fails after storage"),
    ],
)
def test_conflicting_delivery_roles_do_not_trigger_a_checkout_read(old, new):
    catalog, _ = _catalog()
    assert not catalog.source_paths_for(_DELIVERY.replace(old, new), expected_commit=_SHA)


@pytest.mark.parametrize(
    "handoff",
    [
        "Where is manifest validation delegated to AddBundle?",
        "Find where AddBundle doesn't delegate manifest validation.",
        "Where is the validation of the manifest skipped by AddBundle?",
        "Where is the validation of the manifest delegated by import after storage?",
        "Find where AddBundle delegates manifest validation and indexing.",
        "Where does AddBundle delegate the validation of the output?",
        "Where does AddBundle hand off decode validation?",
        "Where does it hand off manifest validation?",
    ],
)
def test_reordering_does_not_reverse_the_directed_call(handoff):
    catalog, sources = _catalog()
    query = _REPORT + " Which helper returns the decoding error? " + handoff
    assert not delegated_error(catalog, query)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and not local.shortlist(query, expected_commit=_SHA)


_HANDOFF = "Where does import hand off validation for AddBundle?"
_CONSEQUENCE = (
    "Which helper returns the decoding error that leaves the archive in an error state "
    "when the manifest is invalid?"
)


@pytest.mark.parametrize(
    "store",
    [
        "_, err := validate(manifest)\n    if err != nil { return }",
        "a.files, dest.err = validate(manifest)",
        "a.files, a.target.err = validate(manifest)",
        "_, a.err = validate(manifest)\n    a.err = nil",
    ],
)
def test_a_reported_failure_must_reach_the_receivers_state(store):
    caller = _CALLER.replace("a.files, a.err = validate(manifest)", store)
    catalog, sources = _catalog(caller)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and not local.shortlist(_HANDOFF + " " + _CONSEQUENCE, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("later", "preserved"),
    [
        ("a.err, _ = checkBackup(manifest)", False),
        ("a.err,   _ = backup.Check(manifest) // retry", False),
        ("_, a.err = retry(manifest)", False),
        ("a.err, a.files = replace(manifest)", False),
        ("other.err, _ = checkBackup(manifest)", True),
        ("a.errBackup, _ = record(a.err)", True),
        ("if a.err != nil { return }", True),
    ],
)
def test_a_later_tuple_write_must_preserve_the_reported_error(later, preserved):
    caller = _CALLER.replace("validate(manifest)", f"validate(manifest)\n    {later}")
    catalog, sources = _catalog(caller)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and local.shortlist(_HANDOFF + " " + _CONSEQUENCE, expected_commit=_SHA) == (
            tuple(sources) if preserved else ()
        )


@pytest.mark.parametrize(
    "operation",
    [
        "codec.Decode(nil)",
        "codec.Decode(other)",
        "codec.Decode(output.data)",
        "codec.Decode(dataCopy)",
    ],
)
def test_the_failing_operation_must_read_the_supplied_input(operation):
    catalog, sources = _catalog(_CALLER, _HELPER.replace("codec.Decode(data)", operation))
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and not local.shortlist(_HANDOFF + " " + _CONSEQUENCE, expected_commit=_SHA)


@pytest.mark.parametrize("operation", ["DecodeEntry", "PacketDecodeFunc", "PacketDecodeFn"])
def test_the_checked_operation_may_read_an_element_of_a_forwarded_slice(operation):
    caller = """// AddBundle imports a manifest.
func (a *Archive) AddBundle(input ...[]byte) *Archive {
    if a.err == nil {
        var entries map[string]*Entry
        entries, a.err = validate(input...)
        return a.attach(filter(entries))
    }
    return a
}
"""
    helper = """// validate validates a manifest.
func validate(values ...[]byte) (map[string]*Entry, error) {
    n, err := check(values...)
    if err != nil {
        return nil, err
    }
    out := make(map[string]*Entry, n/2)
    for i := 0; i < n; i += 2 {
        entry, err := DecodeEntry(values[i+1])
        if err != nil {
            return nil, err
        }
        out[string(values[i])] = entry
    }
    return out, nil
}
"""
    helper = helper.replace("DecodeEntry", operation)
    for arg, ok in (("values[i+1]", True), ("nil", False), ("other[i+1]", False)):
        catalog, sources = _catalog(caller, helper.replace("values[i+1]", arg))
        local = catalog.with_sources(sources, expected_commit=_SHA)
        assert local and local.shortlist(_HANDOFF + " " + _CONSEQUENCE, expected_commit=_SHA) == (
            tuple(sources) if ok else ()
        )


@pytest.mark.parametrize("replacement", ["data = nil", "data, _ = fetch()", "data[0] = 0"])
def test_a_replaced_input_does_not_prove_a_receiver_error(replacement):
    helper = _HELPER.replace("    files, err", f"    {replacement}\n    files, err")
    catalog, sources = _catalog(_CALLER, helper)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(_HANDOFF + " " + _CONSEQUENCE, expected_commit=_SHA)


@pytest.mark.parametrize(
    "site,setup,closing",
    [
        ("caller", "a, _ = getArchive()", ""),
        ("caller", "manifest, _ = getManifest()", ""),
        ("caller", "if a.err == nil {\n        a, _ := newArchive()", "\n    }"),
        ("caller", "if a.err == nil {\n        var _, a Archive", "\n    }"),
        ("caller", "return", ""),
        ("caller", "if (false) {", "\n    }"),
        ("helper", "if ready {\n        var _, data []byte", "\n    }"),
        ("helper", "if ready {\n        data, _ := fetch()", "\n    }"),
        ("helper", "return nil, nil", ""),
        ("helper", "if (false) {", "\n    }"),
    ],
)
def test_receiver_and_input_bindings_must_survive_until_the_error(site, setup, closing):
    caller, helper = _CALLER, _HELPER
    if site == "caller":
        call = "a.files, a.err = validate(manifest)"
        caller = caller.replace(call, f"{setup}\n    {call}{closing}")
    else:
        helper = helper.replace("    files, err", f"    {setup}\n    files, err")
        if closing:
            helper = helper.replace(
                "    return files, nil", "    return files, nil" + closing + "\n    return nil, nil"
            )
    catalog, sources = _catalog(caller, helper)
    query = _HANDOFF + " " + _CONSEQUENCE
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and not local.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    "question",
    [
        _HANDOFF + " " + _CONSEQUENCE,
        _HANDOFF + " Which function returns the decoding error that puts my archive "
        "in an error state when I give AddBundle a corrupt manifest?",
        _HANDOFF + " Which helper returns the decoding error that can leave my archive "
        "in an error state when a malformed manifest is passed in?",
        "Where does AddBundle delegate validation for a manifest? "
        "Which method propagates the decode failure that puts my archive in a failed state "
        "for a bad manifest?",
        "Find where import delegates manifest validation for Archive.AddBundle. "
        "What function returns the error from decoding that leaves the archive in an error state "
        "if I supply a corrupt manifest?",
        "Where is validation of the manifest handed off by AddBundle? "
        "Identify the helper returning the decoding error that leaves the archive in a failure "
        "state on a malformed manifest.",
    ],
)
def test_a_failure_report_can_modify_the_requested_error(question):
    catalog, sources = _catalog()
    assert catalog.source_paths_for(question, expected_commit=_SHA) == tuple(sources)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and local.shortlist(question, expected_commit=_SHA) == tuple(sources)
        assert not local.shortlist(question, expected_commit="b" * 40)
    caller = _CALLER.replace("manifest []byte", "manifest, key []byte").replace(
        "validate(manifest)", "validate(key)"
    )
    catalog, sources = _catalog(caller)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(question, expected_commit=_SHA)


@pytest.mark.parametrize(
    "change",
    [
        ("import", "export"),
        ("import", "AddBundle"),
        ("hand off", "not hand off"),
        ("validation for", "validation to"),
        ("validation for", "confirmation for"),
        ("validation for", "receipt validation for"),
        ("AddBundle", "Queue.AddBundle"),
        ("decoding error", "encoding error"),
        ("returns", "logs"),
        ("leaves", "never leaves"),
        ("archive", "manifest"),
        ("error state", "ready state"),
        ("manifest", "certificate"),
        ("invalid", "valid"),
        ("invalid", "not invalid"),
        ("invalid", "invalid during recovery"),
        ("invalid", "invalid and which retries"),
        ("the manifest is invalid", "I give DeleteBundle a corrupt manifest"),
    ],
)
def test_embedded_failure_must_agree_with_both_sides_of_the_call(change):
    question = _HANDOFF + " " + _CONSEQUENCE
    assert change[0] in question
    catalog, sources = _catalog()
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(question.replace(*change), expected_commit=_SHA)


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
    query = (
        "Where does StoreBlocks hand off conversion for the segment? "
        "Which function returns the encryption error that puts the depot in an error state "
        "when a segment is malformed?"
    )
    assert local.shortlist(query, expected_commit=_SHA) == tuple(sources)
    assert not local.shortlist(query.replace("segment is", "block is"), expected_commit=_SHA)
    assert not local.shortlist(query.replace("encryption", "conversion"), expected_commit=_SHA)
    query = (
        "Where does archive hand off segment conversion for StoreBlocks? "
        "I’m trying to find which helper returns the encryption error that leaves the depot "
        "in an error state for a malformed segment."
    )
    assert local.shortlist(query, expected_commit=_SHA) == tuple(sources)
    assert not local.shortlist(
        query.replace("segment conversion", "record conversion"), expected_commit=_SHA
    )
    assert not local.shortlist(query.replace("find which", "ignore which"), expected_commit=_SHA)
    assert not local.shortlist(query.replace("encryption", "decryption"), expected_commit=_SHA)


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


_FAILURE_INPUT = "I pass a malformed manifest to AddBundle, so my archive fails. "
_FAILURE_ROUTE = "Where is manifest validation handed off by AddBundle?"


@pytest.mark.parametrize("failure", ["the error when decoding fails", "the decoding error"])
@pytest.mark.parametrize("unreachable", [False, True])
def test_a_reported_failure_must_come_from_the_reachable_receiver_assignment(failure, unreachable):
    request = _FAILURE_INPUT + "Which function propagates " + failure + "? " + _FAILURE_ROUTE
    caller, helper = _CALLER, _HELPER
    if unreachable:
        helper = helper.replace("    files, err :=", "    return nil, nil\n    files, err :=")
    else:
        caller = caller.replace("a.err", "other.err")
    assert (caller, helper) != (_CALLER, _HELPER)
    catalog, sources = _catalog(caller, helper)
    for view in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert view and not view.shortlist(request, expected_commit=_SHA)


def test_a_reported_failure_reaches_the_receiver_through_a_verified_conversion():
    q = (
        _FAILURE_INPUT
        + "Which function propagates the error when decoding fails? "
        + _FAILURE_ROUTE
    )
    catalog, sources = _catalog()
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and local.shortlist(q, expected_commit=_SHA) == tuple(sources)


@pytest.mark.parametrize("report", ["", "A manifest sent to AddManifest. "])
@pytest.mark.parametrize("operation", ["the error when decoding fails", "the decoding error"])
@pytest.mark.parametrize("reachable", [True, False])
def test_a_helper_must_reach_the_operation_on_its_input_even_without_a_reported_receiver(
    report, operation, reachable
):
    caller = _CALLER.replace("AddBundle", "AddManifest")
    q = (
        report
        + "Where does AddManifest delegate manifest validation? Which function propagates "
        + operation
        + "?"
    )
    helper = (
        _HELPER
        if reachable
        else _HELPER.replace("    files, err :=", "    return nil, nil\n    files, err :=")
    )
    catalog, sources = _catalog(caller, helper)
    for view in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert view
        assert view.shortlist(q, expected_commit=_SHA) == (tuple(sources) if reachable else ())


@pytest.mark.parametrize("change", ["early return", "dead branch", "other parameter"])
@pytest.mark.parametrize("report", ["", "A manifest sent to AddManifest. "])
def test_a_conditional_error_needs_the_caller_to_forward_the_requested_argument(change, report):
    caller = _CALLER.replace("AddBundle", "AddManifest")
    helper = _HELPER
    if change == "early return":
        caller = caller.replace("    a.files", "    return\n    a.files")
    elif change == "dead branch":
        caller = caller.replace("    a.files", "    if false {\n        a.files").replace(
            "validate(manifest)", "validate(manifest)\n    }"
        )
    else:
        caller = caller.replace("manifest []byte", "manifest, certificate []byte").replace(
            "validate(manifest)", "validate(certificate)"
        )
        helper = helper.replace("a manifest", "a certificate")
    q = (
        report
        + "Where does AddManifest delegate manifest validation? Which function propagates the error when decoding fails?"
    )
    catalog, sources = _catalog(caller, helper)
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and not local.shortlist(q, expected_commit=_SHA)


@pytest.mark.parametrize(
    "prior", ["if len(data) == 0 {\n        return nil, nil\n    }", "log.Println(len(data))"]
)
def test_a_general_error_location_can_follow_a_guard_or_logging(prior):
    caller = _CALLER.replace("AddBundle", "AddManifest")
    helper = _HELPER.replace("    files, err :=", f"    {prior}\n    files, err :=")
    catalog, sources = _catalog(caller, helper)
    q = "Where does AddManifest delegate manifest validation? Which function propagates the decoding error?"
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and local.shortlist(q, expected_commit=_SHA) == tuple(sources)


_CONDITION_FIRST = (
    "Which function propagates the decoding failure when a corrupt manifest in AddBundle "
    "puts my archive into a failed state? "
    "Locate where import delegates the task of validating that manifest, too."
)


@pytest.mark.parametrize(
    "old,new,ok",
    [
        ("task", "work", True),
        ("the task of ", "", True),
        ("when", "if", True),
        ("when", "unless", False),
        ("manifest in", "certificate in", False),
        ("in AddBundle", "from AddBundle", False),
        ("puts", "never puts", False),
        ("my archive", "my queue", False),
        ("decoding", "encoding", False),
        ("import", "export", False),
        ("delegates", "never delegates", False),
        ("validating", "decoding", False),
        ("that manifest", "that certificate", False),
    ],
)
def test_an_error_condition_binds_the_following_handoff(old, new, ok):
    catalog, sources = _catalog()
    query = _CONDITION_FIRST.replace(old, new)
    assert old in _CONDITION_FIRST
    for local in (
        catalog.with_sources(sources, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: sources, expected_commit=_SHA),
    ):
        assert local and local.shortlist(query, expected_commit=_SHA) == (
            tuple(sources) if ok else ()
        )


@pytest.mark.parametrize("sink", ["a.err", "other.err"])
def test_the_embedded_input_needs_the_same_forwarded_error(sink):
    catalog, sources = _catalog(_CALLER.replace("a.err", sink))
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and local.shortlist(_CONDITION_FIRST, expected_commit=_SHA) == (
        tuple(sources) if sink == "a.err" else ()
    )
