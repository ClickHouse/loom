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
