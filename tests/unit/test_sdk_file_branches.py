"""Local source selection for a copy guarded by a named option."""

from textwrap import indent

import pytest
from loom.file_catalog import from_files

_REV = "d" * 40
_IMPL = """def convert(values, *, policy):
    output = {}
    for name in values:
        selected = values[name]
        if policy == KEEP:
            output[name] = selected
    return output
"""
_QUERY = (
    "With policy=KEEP, a key in the input appears unchanged. Where is it copied into the output?"
)


def _catalog(source=_IMPL, other="def configure(policy=KEEP): return policy\n", *, fn="convert"):
    texts = {"src/transform.py": source, "src/options.py": other}
    files = []
    for (path, text), name in zip(texts.items(), (fn, "configure"), strict=True):
        loc = text.count("\n") + 1
        decl = dict(
            name=name,
            qualified_name=path[:-3].replace("/", ".") + "::" + name,
            kind="function",
            tier="treesitter",
            start_line=1,
            end_line=loc,
        )
        files.append(
            dict(
                path=path,
                indexed_commit=_REV,
                size_bytes=len(text.encode()),
                loc=loc,
                declarations=[decl],
            )
        )
    catalog = from_files(
        "org",
        "code-test",
        dict(files=files, total=2, truncated=False, as_of=dict(status="fresh", commit=_REV)),
    )
    assert catalog
    local = catalog.with_sources(texts, expected_commit=_REV)
    assert local
    return local, texts


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "Where is the input key copied to the result when policy=KEEP?",
        "With policy = KEEP, where are input values copied unchanged into the result?",
        "Where is a value copied into the output for policy=KEEP?",
    ],
)
def test_setting_and_copy_operation_resolve_the_same_returned_mapping(query):
    local, texts = _catalog()
    assert not local.catalog.shortlist(query, expected_commit=_REV)
    assert local.shortlist(query, expected_commit=_REV) == ("src/transform.py",)
    assert not local.shortlist(query, expected_commit="1" * 40)
    assert local.catalog.source_paths_for(query, expected_commit=_REV) == tuple(texts)
    assert "selected" not in repr(local)
    calls = []

    def read(commit, paths):
        calls.append((commit, paths))
        return texts

    lazy = local.catalog.defer_sources(read, expected_commit=_REV)
    assert lazy
    assert not lazy.shortlist(query, expected_commit="c" * 40)
    assert not calls
    assert lazy.shortlist(query, expected_commit=_REV) == ("src/transform.py",)
    assert calls == [(_REV, tuple(texts))]


def test_a_direct_reference_to_the_same_input_key_is_also_a_copy():
    local, _ = _catalog(
        _IMPL.replace("policy == KEEP", "KEEP == policy").replace(" = selected", " = values[name]")
    )
    assert local.shortlist(_QUERY, expected_commit=_REV) == ("src/transform.py",)


@pytest.mark.parametrize(
    "changes",
    [
        dict(source=_IMPL.replace("policy == KEEP", "policy != KEEP")),
        dict(source=_IMPL.replace("policy == KEEP", "policy == KEEP and trusted")),
        dict(source=_IMPL.replace("policy == KEEP", "policy == DROP")),
        dict(source=_IMPL.replace(" = selected", " = redact(selected)")),
        dict(source=_IMPL.replace(" = selected", " = values[other]")),
        dict(source=_IMPL.replace("output[name]", "output[rename(name)]")),
        dict(source=_IMPL.replace(" = selected", " = output[name]")),
        dict(source=_IMPL.replace("return output", "return values")),
        dict(source=_IMPL.replace("values[name]", "other_mapping[name]")),
        dict(source=_IMPL.replace("values[name]", "values[name]\n        selected = 1")),
        dict(source=_IMPL.replace("*, policy", "*, mode")),
        dict(source=_IMPL.replace("if policy", "policy = KEEP\n        if policy")),
        dict(source=_IMPL.replace(" = selected", " = selected\n            output.clear()")),
        dict(source='def convert():\n    """' + _IMPL + '"""\n'),
        dict(
            source=_IMPL.replace("if policy", "# if policy").replace(
                "            output", "        output"
            )
        ),
        dict(source=_IMPL + "!"),
        dict(other=_IMPL.replace("convert", "configure")),
        dict(fn="another"),
    ],
)
def test_a_copy_requires_the_same_guard_input_key_and_return_value(changes):
    local, _ = _catalog(**changes)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        "Where is policy=KEEP declared?",
        "Where is the input key copied to the result when policy=keep?",
        "Where is the input key copied to the result when Policy=KEEP?",
        "Where is a key copied to the result for policy=KEEP and mode=ON?",
        "Where is a key copied to the result for policy=KEEP and logged?",
        "Where is a key copied to the result for policy=KEEP in tests?",
        "Where is a key copied to the result for policy=KEEP before sorting?",
        "Where is the encrypted value copied to the output for policy=KEEP?",
        "Where is the key not copied to the result for policy=KEEP?",
        "Where is the key copied to the result for policy==KEEP?",
        "Where is the key copied to the result for policy=KEEP? What happens next?",
        "Where is the value copied to a database with policy=KEEP?",
        "Where is a key copied to the result with policy=KEEP in ExportJob?",
        "With policy=KEEP, the key disappears. Where is it copied into the result?",
        "With policy=KEEP, key 101 arrives unchanged. Where is it copied into the result?",
    ],
)
def test_a_setting_alone_does_not_answer_a_different_request(query):
    local, _ = _catalog()
    assert not local.shortlist(query, expected_commit=_REV)
    assert not local.catalog.source_paths_for(query, expected_commit=_REV)


@pytest.mark.parametrize("assignment", ["policy=DROP", "mode=KEEP"])
def test_other_settings_need_source_to_rule_them_out(assignment):
    local, texts = _catalog()
    query = f"Where is the input key copied to the result when {assignment}?"
    assert local.catalog.source_paths_for(query, expected_commit=_REV) == tuple(texts)
    assert not local.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "source",
    [
        _IMPL.replace(" = values[name]", " = values[name.lower()]"),
        _IMPL.replace(" = selected", " = policy[name]"),
        _IMPL.replace(" = selected", " = values[name]").replace(
            "for name in values:", "for policy in values:"
        ),
        _IMPL.replace(" = selected", " = values[name]").replace("*, policy", "*, policy, KEEP"),
        _IMPL.replace("if policy", "KEEP = selected\n        if policy"),
    ],
)
def test_rebinding_and_key_changes_are_not_copy_evidence(source):
    local, _ = _catalog(source)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "change",
    [
        "output = values",
        "output = policy",
        "output = {}\n    output = values",
    ],
)
def test_aliasing_the_input_is_not_evidence_of_a_copy(change):
    local, _ = _catalog(_IMPL.replace("output = {}", change))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_syntax_error_in_a_competing_copy_withholds_the_result():
    local, _ = _catalog(other=_IMPL.replace("convert", "configure") + "!")
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "arg,flag,key",
    [
        ("dispatch_mode", "PRESERVE_FIELDS", "entries"),
        ("on_error", "FORWARD", "items"),
        ("strategy", "KEEP_RAW", "keys"),
    ],
)
def test_a_policy_with_a_different_name_and_a_typed_result(arg, flag, key):
    src = (
        _IMPL.replace("policy", arg)
        .replace("KEEP", flag)
        .replace("output = {}", "output: dict = {}")
    )
    local, _ = _catalog(src)
    question = f"Where are {key} passed through to the result with {arg}={flag}?"
    assert local.shortlist(question, expected_commit=_REV) == ("src/transform.py",)


@pytest.mark.parametrize(
    "condition", ["if (policy == KEEP):", "if policy == KEEP:\n            # Preserve the value"]
)
def test_other_copy_syntax_still_competes(condition):
    other = _IMPL.replace("convert", "configure").replace("if policy == KEEP:", condition)
    local, _ = _catalog(other=other)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_the_temporary_must_not_replace_the_key():
    local, _ = _catalog(_IMPL.replace("selected", "name"))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "description",
    [
        "the encrypted value appears unchanged",
        "store unchanged entries elsewhere",
        "an api key arrives unchanged while skipping logs",
    ],
)
def test_observations_cannot_request_another_transformation(description):
    q = _QUERY.replace("a key in the input appears unchanged", description)
    local, _ = _catalog()
    assert not local.shortlist(q, expected_commit=_REV)
    assert not local.catalog.source_paths_for(q, expected_commit=_REV)


@pytest.mark.parametrize(
    "source",
    [
        _IMPL.replace("*, policy", "*, policy, **KEEP"),
        _IMPL.replace("    for name", "    import constants as policy\n    for name"),
        _IMPL.replace("    output =", "    global output\n    output ="),
        _IMPL.replace("    for name", "    if policy == KEEP:\n        return {}\n    for name"),
        _IMPL.replace(
            "        selected = values[name]\n        if policy == KEEP:\n            output[name] = selected",
            "        if policy != KEEP:\n            if policy == KEEP:\n                output[name] = values[name]",
        ),
        _IMPL.replace(
            "        selected = values[name]\n        if policy == KEEP:\n            output[name] = selected",
            "        if False:\n            if policy == KEEP:\n                output[name] = values[name]",
        ),
        _IMPL.replace("    for name", "    return output\n    for name"),
    ],
)
def test_unsupported_names_and_competing_conditions_do_not_corroborate_a_copy(source):
    local, _ = _catalog(source=source)
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_an_unrelated_helper_can_share_the_scope_but_cannot_replace_the_option():
    def nested(name):
        return _IMPL.replace("    for name", f"    def {name}(): return 0\n    for name")

    local, _ = _catalog(nested("count"))
    assert local.shortlist(_QUERY, expected_commit=_REV) == ("src/transform.py",)
    for name in ("policy", "values", "KEEP", "output"):
        local, _ = _catalog(nested(name))
        assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_checkout_with_no_copy_candidate_does_not_need_a_syntax_tree(monkeypatch):
    from loom import file_branches

    def unexpected(*args, **kwargs):
        pytest.fail("No guarded write in this listing")

    monkeypatch.setattr(file_branches.ast, "parse", unexpected)
    _catalog(_IMPL.replace("output[name] = selected", "output.update(selected)"))


@pytest.mark.parametrize(
    "scope",
    [
        "def build():\n",
        "class Parser:\n    class Mode:\n",
        "if optional_backend:\n",
    ],
)
def test_an_indexed_competing_definition_can_be_in_a_nested_scope(scope):
    other = scope + indent(_IMPL.replace("convert", "configure"), "    " * scope.count("\n"))
    local, _ = _catalog(other=other)
    assert not local.shortlist(_QUERY, expected_commit=_REV)
    local, _ = _catalog(source=other.replace("configure", "convert"))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("jump", ["break", "continue", "raise ValueError", "return output"])
def test_a_jump_inside_the_loop_can_prevent_the_copy(jump):
    local, _ = _catalog(_IMPL.replace("        selected =", f"        {jump}\n        selected ="))
    assert not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "question",
    [
        "Where does the code copy extra keys from the input to the result? I'm using mode=PASS.",
        "I've set mode=PASS. An unexpected entry shows up in the output unchanged. Where is it copied?",
        "With mode=PASS, my extra keys come back unchanged. Which method copies them to the returned dict?",
        "Where's the unrecognized input value copied into the result when I set mode=PASS?",
        "Where is a key copied from my input to the result when mode=PASS?",
        "Where do unknown items get carried over to the returned mapping? I use mode=PASS.",
        "An extra key appears unchanged in the output. With mode=PASS, where does the code copy it?",
        "Which function passes the input values through to the result? I’ve set mode = PASS.",
        "Where are those extra entries copied into the output? They come through unchanged with mode=PASS.",
        "With mode=PASS, an additional key isn’t changed. Where does it get copied to the result?",
        "Could you show me where the code passes unexpected keys through to the output with mode=PASS?",
        "With `mode=PASS`, an unknown key appears unchanged in the mapping. Where is it copied to the result?",
        "When I load with mode=PASS, a key I didn't declare appears intact. Where does it get copied into the output?",
    ],
)
def test_option_and_copy_can_be_reported_in_either_order(question):
    source = _IMPL.replace("policy", "mode").replace("KEEP", "PASS")
    local, texts = _catalog(source)
    expected = ("src/transform.py",)
    assert local.catalog.source_paths_for(question, expected_commit=_REV) == tuple(texts)
    assert local.shortlist(question, expected_commit=_REV) == expected
    lazy = local.catalog.defer_sources(lambda *_: texts, expected_commit=_REV)
    assert lazy and lazy.shortlist(question, expected_commit=_REV) == expected


@pytest.mark.parametrize(
    "question",
    [
        "Where does the code copy extra keys from the result to the input? I'm using policy=KEEP.",
        "With policy=KEEP, a value appears unchanged. Where are the keys copied to the output?",
        "With policy=KEEP, extra keys come back unchanged. Where is it copied to the result?",
        "Where is it copied to the result? I've set policy=KEEP.",
        "Where's an input value copied to the result? I haven't set policy=KEEP.",
        "Where are entries copied to the result? I'm using policy=KEEP for encrypted fields.",
        "Where does the code copy the input key? I've set policy=KEEP.",
        "I use policy=KEEP. An unexpected entry shows up in the database unchanged. Where is it copied?",
        "With policy=KEEP the item isn't copied. Where is it copied to the output?",
        "With policy=KEEP, a key in the input appears unchanged. Where are values copied into the result?",
        "With policy=KEEP, a key shows up unchanged. Where is it copied into the result and logged?",
        "Where's the extra key copied to the result? I've set Policy=KEEP.",
        "Where's the extra key copied to the result? I've set policy=Keep.",
        "Where are the input keys copied to the output? I use policy=KEEP. Please include tests.",
        "With policy=KEEP, a key I didn't encrypt arrives intact. Where is it copied to the result?",
        "Where is an input key copied into the result with policy='KEEP'?",
        "Where does the code copy an input key over through to the result with policy=KEEP?",
        "Where is an input key copied from the result with policy=KEEP?",
        "Where is an entry copied from the output into the input with policy=KEEP?",
        "Where is a value copied from the backup to the output for policy=KEEP?",
    ],
)
def test_a_copy_requires_a_consistent_entry_option_and_destination(question):
    local, _ = _catalog()
    assert not local.catalog.source_paths_for(question, expected_commit=_REV)
    assert not local.shortlist(question, expected_commit=_REV)


def test_the_report_keeps_its_unknown_key_qualifier_when_it_supplies_the_destination():
    source = _IMPL.replace("in values:", "in allowed:")
    local, _ = _catalog(source)
    report = "I've set policy=KEEP. A key appears unchanged in the result. Where is it copied?"
    assert local.shortlist(report, expected_commit=_REV) == ("src/transform.py",)
    extra = report.replace("A key", "An unexpected key")
    assert not local.shortlist(extra, expected_commit=_REV)
    undeclared = report.replace("A key", "A key I didn't declare")
    assert not local.shortlist(undeclared, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        "With strategy=RETAIN, where does loading copy an unrecognized incoming property as is into the resulting object?",
        "Where does importing copy an extra input key verbatim into the output with strategy=RETAIN?",
        "When I use strategy=RETAIN, where does deserialization pass an unexpected field from the input through to the returned data?",
        "Where does conversion copy an additional incoming entry straight into the result? I use strategy=RETAIN.",
    ],
)
def test_an_input_operation_can_be_the_actor_of_a_mapping_copy(query):
    source = _IMPL.replace("policy", "strategy").replace("KEEP", "RETAIN")
    local, texts = _catalog(source)
    assert local.catalog.source_paths_for(query, expected_commit=_REV) == tuple(texts)
    lazy = local.catalog.defer_sources(lambda *_: texts, expected_commit=_REV)
    assert lazy
    for reader in (local, lazy):
        assert reader.shortlist(query, expected_commit=_REV) == ("src/transform.py",)
    for rival in (
        source.replace("in values:", "in permitted:"),
        source.replace(" = selected", " = clean(selected)"),
    ):
        other, _ = _catalog(rival)
        assert not other.shortlist(query, expected_commit=_REV)
    exporter, _ = _catalog(source.replace("convert", "export"), fn="export")
    assert not exporter.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("parsing", "saving"),
        ("parsing", "parsing a header"),
        ("incoming", "outgoing"),
        ("unexpected", "encrypted"),
        ("unexpected incoming property", "a class property"),
        ("unchanged", "in reverse"),
        ("the result", "the input"),
        ("copy", "remove"),
    ],
)
def test_a_process_does_not_authorize_a_different_copy(old, new):
    local, _ = _catalog()
    query = "With policy=KEEP, where does parsing copy an unexpected incoming property unchanged into the result?"
    other = query.replace(old, new)
    assert not local.catalog.source_paths_for(other, expected_commit=_REV)
    assert not local.shortlist(other, expected_commit=_REV)


@pytest.mark.parametrize("verb", ["import", "load", "parse", "convert", "deserialize"])
@pytest.mark.parametrize(
    "case",
    [
        "When I {} with policy=KEEP, where are undeclared fields copied into the result?",
        "I {} with policy=KEEP. Which method copies unexpected fields into the returned dict?",
        "Where are unexpected keys copied into the returned dict when I {} with `policy=KEEP`?",
    ],
)
def test_an_operation_named_at_the_assignment_cannot_match_export(verb, case):
    query = case.format(verb)
    local, _ = _catalog()
    assert local.shortlist(query, expected_commit=_REV) == ("src/transform.py",)
    for impl in ("export", "save", "dump", "serialize", "encode", "unknown"):
        exporter, _ = _catalog(_IMPL.replace("convert", impl), fn=impl)
        assert not exporter.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "ask",
    [
        "With policy=KEEP, an unexpected field appears unchanged in the loaded object. Where is it copied?",
        "Where are undeclared fields copied into the loaded data when policy=KEEP?",
        "With policy=KEEP, where does it copy extra items unchanged into a loaded mapping?",
        "With policy=KEEP, my extra key is not changed in the loaded result. Where is it copied?",
    ],
)
def test_loaded_results_also_name_the_direction(ask):
    for fn, expected in [
        ("load_record", ("src/transform.py",)),
        ("export_records", ()),
        ("parse_and_dump", ()),
    ]:
        local, texts = _catalog(_IMPL.replace("convert", fn), fn=fn)
        deferred = local.catalog.defer_sources(
            lambda *_, source=texts: source, expected_commit=_REV
        )
        assert deferred
        for select in (local, deferred):
            assert select.shortlist(ask, expected_commit=_REV) == expected


def test_a_copy_check_and_call_inspection_share_a_parse_within_one_build(monkeypatch):
    import ast
    from unittest.mock import Mock

    from tests.unit.test_sdk_file_handoffs import _catalog as linked

    sources = {
        "src/transform.py": _IMPL,
        "src/options.py": "def apply(data): return convert(data)\n",
    }
    catalog = linked(sources, links=((1, 0, 0, 0),))
    parse = Mock(wraps=ast.parse)
    monkeypatch.setattr(ast, "parse", parse)
    for run in (1, 2):
        local = catalog.with_sources(sources, expected_commit=catalog.commit)
        assert local and local.shortlist(_QUERY, expected_commit=catalog.commit) == (
            "src/transform.py",
        )
        assert sum(call.args[0] == _IMPL for call in parse.call_args_list) == run
