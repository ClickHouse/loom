"""A local pair needs a directed call, an insertion and a matching exception."""

import ast
from typing import Any

import pytest
from loom.file_catalog import from_files
from loom.file_validators import _bindings

_SHA = "f" * 40
_FORM = """from acme import rules as builtin

class GroupCode(Base):
    def __init__(self, *args):
        super().__init__(*args)
        rule = builtin.GroupCode()
        self.rules.insert(0, rule)
"""
_RULE = """import re

class GroupCode:
    EXEMPT = ('pilot', 'sandbox')
    FORMAT = re.compile(r'[0-9]+')

    def __call__(self, code):
        label, suffix = code.rsplit('~', 1)
        if suffix not in self.EXEMPT:
            if not self.FORMAT.fullmatch(suffix):
                raise ValueError(code)
        return code
"""
_QUERY = (
    "GroupCode accepts ~pilot. Where is the default check inserted before custom rules, "
    "and why can that suffix skip the regular expression?"
)
_FILTER = """from . import rules

class AccessKey:
    def __init__(self, filters):
        super().__init__(filters)
        self.filters.insert(0, rules.AccessKey())
"""
_ACCESS = """import re

class AccessKey:
    RESERVED = ('staff',)
    syntax = re.compile('^[A-Z]+$')

    def __call__(self, name):
        if name not in self.RESERVED and not self.syntax.match(name):
            raise ValueError
        return name
"""
_SECOND = (
    "For AccessKey, why does the name 'staff' bypass the pattern? "
    "Where does the internal filter run ahead of user filters?"
)
_SCHEDULED = (
    "Where does a GroupCode field arrange for its built-in check to run before my rules? "
    "What lets a code ending in ~pilot bypass the usual suffix pattern?"
)
_CONDITIONAL = (
    "Why is the suffix exempt from the regex when a GroupCode field lets a code "
    "ending with ~sandbox through? I also want to know where the field runs its default "
    "rule ahead of my rules."
)
_FIELD = _FORM.replace("class GroupCode(Base):", 'class GroupCode(Base):\n    """A code field."""')
_FILES = ("src/acme/forms.py", "src/acme/rules.py")


def _file(path, source):
    rows = []
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ClassDef):
            continue
        qualified = path[:-3].replace("/", ".") + "::" + node.name
        members: list[ast.ClassDef | ast.FunctionDef] = [node]
        members.extend(stmt for stmt in node.body if isinstance(stmt, ast.FunctionDef))
        for d in members:
            rows.append(
                dict(
                    name=d.name,
                    qualified_name=qualified if d is node else qualified + "::" + d.name,
                    kind="class" if d is node else "function",
                    start_line=d.lineno,
                    end_line=d.end_lineno,
                    tier="treesitter",
                )
            )
    return dict(
        path=path,
        size_bytes=len(source.encode()),
        loc=source.count("\n") + 1,
        indexed_commit=_SHA,
        declarations=rows,
        links=[],
    )


def _catalog(caller=_FORM, validator=_RULE, *, extra="", mode="normal"):
    texts = dict(zip(_FILES, (caller, validator), strict=True))
    if extra:
        texts["src/acme/other.py"] = extra
    files: list[dict[str, Any]] = [_file(p, s) for p, s in texts.items()]
    if mode == "reverse":
        files[1]["links"] = [[1, 0, 0, "calls"]]
    elif mode != "absent":
        files[0]["links"] = [[1, 1, 0, "calls"]]
    if mode == "wrong_span":
        files[1]["declarations"][0]["end_line"] -= 1
    if mode == "unverified":
        files[0]["declarations"][1]["tier"] = "scip"
    if mode == "another":
        files[0]["links"].append([1, 2, 0, "calls"])
    catalog = from_files(
        "org",
        "code-one",
        dict(
            files=files,
            total=len(files),
            truncated=False,
            as_of={"commit": _SHA, "status": "fresh"},
        ),
        include_links=True,
    )
    assert catalog
    return catalog, texts


@pytest.mark.parametrize(
    ("source", "target", "query", "expected"),
    [
        (_FORM, _RULE, _QUERY, _FILES),
        (_FORM, _RULE, _QUERY.replace("~pilot", "~sandbox"), _FILES),
        (
            _FORM,
            _RULE,
            "Where does GroupCode insert its default check before custom rules, "
            "and why can the suffix ~pilot skip the regular expression?",
            _FILES,
        ),
        (_FILTER, _ACCESS, _SECOND, _FILES[::-1]),
        (_FIELD, _RULE, _SCHEDULED, _FILES),
        (_FIELD, _RULE, _CONDITIONAL, _FILES[::-1]),
        (_FIELD.replace("insert(0", "insert(1"), _RULE, _CONDITIONAL, ()),
        (_FIELD, _RULE.replace("suffix not in", "suffix in"), _CONDITIONAL, ()),
        (
            _FILTER,
            _ACCESS,
            "When AccessKey accepts the name 'staff', what lets it bypass the pattern? "
            "I'd like to see where it registers its internal filter before user filters.",
            _FILES[::-1],
        ),
        (
            _FILTER,
            _ACCESS,
            "Where is the default filter put before my filters? "
            "What exempts the name from the usual regex when AccessKey accepts 'staff'?",
            _FILES,
        ),
        (
            _FORM,
            _RULE,
            "Where does GroupCode schedule the default rule to run ahead of custom rules, "
            "and why can the suffix ~sandbox skip the regex?",
            _FILES,
        ),
        (
            _FILTER,
            _ACCESS,
            "Why does the name 'staff' bypass the pattern? "
            "Where does AccessKey arrange for the internal filter to run before user filters?",
            _FILES[::-1],
        ),
        (
            _FILTER,
            _ACCESS,
            "Why does the name 'staff' bypass the pattern, "
            "and where does AccessKey schedule its standard filter to run before user filters?",
            _FILES[::-1],
        ),
    ],
)
def test_both_operations_need_the_link_and_the_exact_literal(source, target, query, expected):
    catalog, texts = _catalog(source, target)
    kw = dict(expected_commit=_SHA)
    assert not catalog.shortlist(query, **kw)
    local = catalog.with_sources(texts, **kw)
    reads = []

    def read(commit, paths):
        reads.append((commit, paths))
        return texts

    lazy = catalog.defer_sources(read, **kw)
    assert local and lazy
    assert not lazy.shortlist(query, expected_commit="d" * 40)
    assert not reads
    assert catalog.source_paths_for(query, **kw) == _FILES
    for reader in (local, lazy, lazy):
        assert reader.shortlist(query, **kw) == expected
    assert reads == [(_SHA, _FILES)]


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "absent"},
        {"mode": "reverse"},
        {"mode": "unverified"},
        {"mode": "another", "extra": "class Other: pass"},
        {"extra": "class GroupCode: pass"},
    ],
)
def test_an_ambiguous_or_indirect_relationship_needs_no_checkout(changes):
    catalog, texts = _catalog(**changes)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_SHA)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("~pilot", "~prod"),
        _QUERY.replace("~pilot", ":pilot"),
        _QUERY.replace("~pilot", "~Pilot"),
        _QUERY.replace("~pilot", "~pilot.backup"),
        _QUERY.replace("~pilot", "~pilot or ~demo"),
        _QUERY.replace("~pilot", "other codes"),
        _QUERY.replace("GroupCode", "GroupId"),
        _QUERY.replace("GroupCode", "GroupCode and TeamCode"),
        _QUERY.replace("before", "after"),
        _QUERY.replace("before", "instead of"),
        _QUERY.replace("default check", "custom check"),
        _QUERY.replace("custom rules", "custom handlers"),
        _QUERY.replace("suffix", "label"),
        _QUERY.replace("skip", "enable"),
        _QUERY.replace("skip", "not skip"),
        _QUERY.replace("regular expression", "database lookup"),
        _QUERY.replace("default check", "default test"),
        _QUERY.replace("Where", "In the docs where"),
        _QUERY.split(", and")[0] + "?",
        _QUERY + " Where is it serialized?",
        _SECOND.replace("'staff'", "'staffing'"),
    ],
)
def test_unrelated_or_ambiguous_questions_stay_unresolved(query):
    catalog, texts = _catalog(_FILTER, _ACCESS) if "AccessKey" in query else _catalog()
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("built-in check", "custom rule"),
        ("built-in check", "built-in suffix"),
        ("built-in check", "built-in check and default rule"),
        ("to run before", "to run after"),
        ("to run before", "not to run before"),
        ("to run before", "to run and skip"),
        ("before my rules", "before my rules and the pattern"),
        ("built-in check to run before my rules", "internal rule to run before my suffix"),
        ("arrange for", "avoid scheduling"),
        ("a GroupCode field", "a GroupCode suffix"),
        ("~pilot", "~Pilot"),
        ("suffix pattern", "custom pattern"),
        ("suffix pattern", "field pattern"),
        ("bypass", "arrange for a check to bypass"),
    ],
)
def test_scheduling_binds_the_check_and_its_ordered_sequence(old, new):
    catalog, texts = _catalog(_FIELD, _RULE)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_SCHEDULED.replace(old, new), expected_commit=_SHA)


def test_a_second_bypass_target_inside_the_first_question_is_still_ambiguous():
    query = (
        "Why does the name 'staff' bypass the filters and the pattern, "
        "and where does AccessKey schedule its standard filter to run before user filters?"
    )
    catalog, texts = _catalog(_FILTER, _ACCESS)
    assert not catalog.source_paths_for(query, expected_commit=_SHA)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


def test_the_internal_check_cannot_identify_an_unrelated_user_sequence():
    query = (
        "For AccessKey, why does the name 'staff' bypass the pattern, "
        "and where does the internal filter run ahead of user names?"
    )
    catalog, texts = _catalog(_FILTER, _ACCESS)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "wrong_span"},
        {"caller": _FORM.replace("from acme", "from elsewhere")},
        {"caller": _FORM.replace("builtin.GroupCode", "builtin.Other")},
        {"caller": _FORM.replace("builtin.GroupCode", "other.GroupCode")},
        {"caller": _FORM.replace("rule = ", "builtin = wrong\n        rule = ")},
        {"caller": _FORM.replace("rule = ", "raise RuntimeError\n        rule = ")},
        {"caller": _FORM.replace("rule = ", "self = other\n        rule = ")},
        {"caller": _FORM.replace("(self,", "(owner,")},
        {"caller": _FORM + "GroupCode = Other\n"},
        {"caller": _FORM.replace("insert(0, rule)", "insert(1, rule)")},
        {"caller": _FORM.replace("insert(0, rule)", "insert(False, rule)")},
        {"caller": _FORM.replace("insert(0, rule)", "append(rule)")},
        {"caller": _FORM.replace("insert(0, rule)", "insert(0, other)")},
        {"caller": _FORM.replace("self.rules", "rule = other\n        self.rules")},
        {"caller": _FORM + "        self.rules.clear()\n"},
        {"validator": _RULE.replace("not in", "in")},
        {"validator": _RULE.replace("suffix not in", "label not in")},
        {"validator": _RULE.replace("fullmatch(suffix)", "fullmatch(label)")},
        {"validator": _RULE.replace("self.EXEMPT", "self.EXTRA")},
        {"validator": _RULE.replace("if not self.FORMAT", "if self.FORMAT")},
        {"validator": _RULE.replace("re.compile", "other.compile")},
        {"validator": _RULE.replace("r'[0-9]+'", "None")},
        {"validator": _RULE.replace("r'[0-9]+'", "untrusted()")},
        {"validator": _RULE.replace("import re", "import pretend as re")},
        {"validator": _RULE.replace("FORMAT =", "re = substitute\n    FORMAT =")},
        {"validator": _RULE.replace("FORMAT =", "EXEMPT: tuple = ()\n    FORMAT =")},
        {"validator": _RULE.replace("FORMAT =", "del EXEMPT\n    FORMAT =")},
        {"validator": _RULE.replace("label, suffix", "return code\n        label, suffix")},
        {"validator": _RULE.replace("label, suffix", "raise ValueError\n        label, suffix")},
        {"validator": _RULE.replace("label, suffix", "self = other\n        label, suffix")},
        {"validator": _RULE.replace("label, suffix", "yield code\n        label, suffix")},
        {"validator": _RULE.replace("(self, code)", "(owner, code)")},
        {"validator": _RULE + "    __call__ = other\n"},
        {"validator": _RULE.replace("'sandbox'", r"'\ud800'")},
        {
            "validator": _RULE.replace(
                "if suffix", "if suffix == 'pilot': raise ValueError\n        if suffix"
            )
        },
        {
            "validator": _RULE.replace(
                "if suffix", "if not self.OTHER.match(suffix): raise ValueError\n        if suffix"
            )
        },
        {"validator": _RULE.replace("raise ValueError(code)", "pass")},
        {"validator": _RULE.replace("return code", "return None")},
        {"validator": _RULE.replace("'pilot', ", "").replace("FORMAT =", "# pilot\n    FORMAT =")},
        {"validator": _RULE.replace("if suffix", "suffix = 'other'\n        if suffix")},
        {"validator": _RULE.replace("if suffix", "self.EXEMPT = ()\n        if suffix")},
        {
            "validator": _RULE.replace(
                "if suffix", "if not self.FORMAT.match(suffix): raise ValueError\n        if suffix"
            )
        },
    ],
)
def test_neither_text_matching_nor_a_direct_call_proves_the_bypass(changes):
    catalog, texts = _catalog(**changes)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


def test_unlinked_constructors_do_not_parse_any_source(monkeypatch):
    catalog, texts = _catalog(mode="absent")

    def unexpected(*args, **kwargs):
        pytest.fail("Checking ordinary source needs no candidate class syntax")

    monkeypatch.setattr(ast, "parse", unexpected)
    assert catalog.with_sources(texts, expected_commit=_SHA)


@pytest.mark.parametrize(
    "change",
    [
        {
            "validator": _RULE.replace(
                "label, suffix =",
                'if code.endswith("~pilot"): raise ValueError(code)\n        label, suffix =',
            )
        },
        {
            "validator": _RULE.replace(
                "label, suffix =", "if True: raise ValueError(code)\n        label, suffix ="
            )
        },
        {
            "validator": _RULE.replace(
                "label, suffix =",
                'if not code or "!" not in code: raise ValueError(code)\n        label, suffix =',
            )
        },
        {"caller": _FORM.replace("rule = builtin", "if True: return\n        rule = builtin")},
        {
            "caller": _FORM.replace(
                "rule = builtin", "builtin.GroupCode = other\n        rule = builtin"
            )
        },
        {"validator": _RULE + "\nGroupCode.EXEMPT = ()\n"},
        {"validator": _RULE + "\ndel GroupCode.EXEMPT\n"},
        {"validator": _RULE + "\nGroupCode.FORMAT = None\n"},
        {"validator": _RULE + "\nGroupCode.__call__ = other\n"},
        {"caller": _FORM + "\nGroupCode.__init__ = other\n"},
    ],
)
def test_a_member_replacement_or_earlier_exit_can_prevent_the_check(change):
    catalog, texts = _catalog(**change)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize(
    "object_",
    [
        "user-provided regex",
        "custom regular expression",
        "custom rules and the regular expression",
        "rules and the regular expression",
    ],
)
def test_bypassing_the_default_pattern_does_not_bypass_the_custom_rules(object_):
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(
        _QUERY.replace("regular expression", object_), expected_commit=_SHA
    )


def test_the_first_part_may_have_a_separate_check_and_the_separator_can_be_required():
    target = _RULE.replace(
        "label, suffix =",
        'if not code or "~" not in code: raise ValueError(code)\n        label, suffix =',
    ).replace(
        "if suffix", "if not self.LABEL.match(label): raise ValueError(code)\n        if suffix"
    )
    catalog, texts = _catalog(validator=target)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(_QUERY, expected_commit=_SHA) == _FILES


@pytest.mark.parametrize(
    "change",
    [
        {
            "caller": _FORM.replace(
                "rule = builtin", "if True: raise ValueError\n        rule = builtin"
            )
        },
        {
            "caller": _FORM.replace(
                "rule = builtin", "if args: raise ValueError\n        rule = builtin"
            )
        },
        {
            "caller": _FORM.replace(
                "rule = builtin", "builtin.GroupCode.EXEMPT = ()\n        rule = builtin"
            )
        },
        {"caller": _FORM + "\nbuiltin.GroupCode.FORMAT = None\n"},
        {
            "caller": _FORM.replace(
                "rule = builtin", "builtin.GroupCode.__call__ = other\n        rule = builtin"
            )
        },
        {
            "validator": _RULE.replace(
                "label, suffix =", "message = self.check(code)\n        label, suffix ="
            ).replace(
                "    def __call__",
                "    def check(self, item):\n        raise ValueError(item)\n\n    def __call__",
            )
        },
    ],
)
def test_initialization_cannot_bypass_the_validator_or_rewrite_its_rules(change):
    catalog, texts = _catalog(**change)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


def test_validator_and_copy_evidence_share_a_parse_during_setup(monkeypatch):
    text = (
        _FORM
        + """
def build(item, mode):
    result = {}
    if mode == COPY:
        result["name"] = item["name"]
    return result
"""
    )
    catalog, texts = _catalog(text)
    parse = ast.parse
    seen = []

    def observe(source, *args, **kwargs):
        if source in texts.values():
            seen.append(source)
        return parse(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", observe)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(_QUERY, expected_commit=_SHA) == _FILES
    assert seen.count(text) == 1
    assert seen.count(_RULE) == 1


@pytest.mark.parametrize("member", ["EXEMPT", "FORMAT", "__call__"])
def test_the_importing_class_cannot_overwrite_the_imported_check(member):
    source = _FORM.replace(
        "    def __init__", f"    builtin.GroupCode.{member} = ()\n    def __init__"
    )
    catalog, texts = _catalog(caller=source)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize("pattern", [True, False])
def test_building_a_diagnostic_must_not_apply_the_pattern_in_advance(pattern):
    message = (
        "self.FORMAT.fullmatch(item.rsplit('~', 1)[1])" if pattern else "self.error.format(item)"
    )
    target = (
        _RULE.replace(
            "    def __call__",
            "    def explain(self, item):\n        return " + message + "\n\n    def __call__",
        )
        .replace("label, suffix =", "message = self.explain(code)\n        label, suffix =")
        .replace("raise ValueError(code)", "raise ValueError(message)")
    )
    catalog, texts = _catalog(validator=target)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(_QUERY, expected_commit=_SHA) == (() if pattern else _FILES)


@pytest.mark.parametrize("write", ["builtin.GroupCode = str", "del builtin.GroupCode"])
def test_the_imported_constructor_cannot_be_rebound_in_a_class_body(write):
    source = _FORM.replace("    def __init__", f"    {write}\n    def __init__")
    catalog, texts = _catalog(caller=source)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


def test_the_target_module_cannot_replace_the_imported_constructor():
    catalog, texts = _catalog(validator=_RULE + "\nGroupCode.__init__ = None\n")
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize(
    "ref", ["first, before", "first, ahead of", "at the front, before", "before", "ahead of"]
)
@pytest.mark.parametrize(
    "check,queue,ok",
    [
        ("filter", "user filters", True),
        ("filter", "user names", False),
        ("name", "user filters", False),
        ("filter", "my names and my filters", False),
        ("filter", "user filters and the pattern", False),
        ("filter", "user names before user filters", False),
    ],
)
def test_queue_comes_from_the_precedence_target_and_the_internal_operation(check, queue, ref, ok):
    catalog, texts = _catalog(_FILTER, _ACCESS)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    query = f"For AccessKey, why does the name 'staff' bypass the pattern, and where does the internal {check} run {ref} {queue}?"
    assert local and local.shortlist(query, expected_commit=_SHA) == (_FILES[::-1] if ok else ())


@pytest.mark.parametrize("owner", ["", "the ", "the user ", "the custom ", "my ", "user-provided "])
@pytest.mark.parametrize("reverse", [True, False])
def test_a_queue_can_have_an_article_without_a_possessive(owner, reverse):
    catalog, texts = _catalog(_FILTER, _ACCESS) if reverse else _catalog()
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local
    query = _SECOND if reverse else _QUERY
    queue = "filters" if reverse else "rules"
    phrase = "user filters" if reverse else "custom rules"
    expected = _FILES[::-1] if reverse else _FILES
    assert local.shortlist(query.replace(phrase, owner + queue), expected_commit=_SHA) == expected
    assert not local.shortlist(query.replace(phrase, owner + "names"), expected_commit=_SHA)


@pytest.mark.parametrize(
    ("query", "reverse"),
    [
        (
            "Where's the default check placed ahead of the rules I supply? "
            "Why doesn't the suffix have to match the regex? BatchTag accepts ~draft.",
            False,
        ),
        (
            "What exempts the suffix ~draft from the normal regex? "
            "Where does BatchTag put its built-in rule in front of my own rules?",
            True,
        ),
        (
            "A BatchTag field accepts a tag ending in ~draft. "
            "Why isn't that suffix checked against the pattern, and where is its internal rule "
            "scheduled to run before my custom rules?",
            True,
        ),
        (
            "My BatchTag field lets a tag ending with ~draft through. "
            "What exempts that suffix from the regex, and where does the field arrange for "
            "its own check to run ahead of my rules?",
            True,
        ),
        (
            "Where is the default rule placed before the rules I supply? "
            "What lets that suffix skip the pattern? BatchTag lets ~draft through.",
            False,
        ),
        (
            "Why does BatchTag let a tag ending in ~draft through even though its suffix "
            "doesn't match the pattern? Where is the default check put before user rules?",
            True,
        ),
        (
            "Where does BatchTag make its standard check run before user-supplied rules "
            "and why is the pattern skipped for the suffix ~draft?",
            False,
        ),
        (
            "BatchTag accepts ~draft. Where does it add its default rule before the rules I’ve provided? "
            "What lets that suffix bypass the usual regular expression?",
            False,
        ),
        (
            "Why is the suffix ~draft exempt from the regex? "
            "Which method puts BatchTag's built-in check ahead of my rules?",
            True,
        ),
    ],
)
def test_the_literal_can_be_reported_separately_from_either_requested_operation(query, reverse):
    left = _FIELD.replace("GroupCode", "BatchTag").replace("A code field.", "A tag field.")
    right = _RULE.replace("GroupCode", "BatchTag").replace("pilot", "draft")
    catalog, texts = _catalog(left, right)
    expected = _FILES[::-1] if reverse else _FILES
    assert catalog.source_paths_for(query, expected_commit=_SHA) == _FILES
    for reader in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert reader and reader.shortlist(query, expected_commit=_SHA) == expected
        assert not reader.shortlist(query, expected_commit="1" * 40)


@pytest.mark.parametrize(
    "question",
    [
        "Why doesn't the name 'staff' need to match the regex? "
        "Where is the default filter put before my filters in AccessKey?",
        "For AccessKey, what lets 'staff' bypass the name pattern "
        "and where does the built-in filter run ahead of the filters I provide?",
        "AccessKey accepts the name 'staff'. Why is it exempt from the regular expression? "
        "Where does it schedule the standard filter before my own filters?",
        "AccessKey lets the name 'staff' through. Why is it exempt from the regex? "
        "Where does it run its own filter before custom filters?",
        "Why does the default pattern get skipped for the name 'staff'? "
        "Where does AccessKey register its built-in filter before custom filters?",
    ],
)
def test_an_unsplit_value_can_supply_the_subject_of_an_exception(question):
    catalog, texts = _catalog(_FILTER, _ACCESS)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(question, expected_commit=_SHA) == _FILES[::-1]


@pytest.mark.parametrize(
    "question",
    [
        _QUERY.replace(
            "that suffix skip the regular expression", "the regular expression skip that suffix"
        ),
        _QUERY.replace(
            "that suffix skip the regular expression", "that suffix skip my regular expression"
        ),
        _QUERY.replace("default check inserted", "default check skipped"),
        _QUERY.replace("inserted before", "inserted after"),
        _QUERY.replace(
            "the default check inserted before custom rules",
            "a custom rule inserted before the default check",
        ),
        _QUERY.replace("why can", "why can’t"),
        _QUERY.replace("skip", "fail"),
        _QUERY.replace("can that suffix skip", "doesn't that suffix match"),
        _QUERY.replace("can that suffix skip", "isn't that suffix exempt from"),
        _QUERY.replace("why can that suffix skip", "why does that suffix have to match"),
        _QUERY.replace("the regular expression", "the regular expression and all checks"),
        _QUERY.replace("GroupCode accepts", "GroupCode rejects"),
        _QUERY.replace("GroupCode accepts", "GroupCode doesn't accept"),
        _QUERY.replace("GroupCode accepts", "Other accepts"),
        _QUERY.replace("GroupCode accepts", "GroupCode or Other accepts"),
        _QUERY.replace("~pilot.", "~pilot. Where is the default declared?"),
        "Why is ~pilot exempt from the suffix regex? Where does GroupCode run my rules before its built-in check?",
        "Where does GroupCode register its built-in check ahead of my rules? Why is the label ~pilot exempt from the regex?",
        "What exempts the suffix ~pilot from the input regex? Where is GroupCode's default check put first in the rules?",
        "Why is the suffix ~pilot exempt from a custom regex? Where does GroupCode put its default rule ahead of user rules?",
    ],
)
def test_precedence_and_bypass_are_directed_and_keep_their_qualifiers(question):
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(question, expected_commit=_SHA)


@pytest.mark.parametrize(
    "question",
    [
        "Where does GroupCode place its check before my rules? Why does the suffix ~pilot skip the regex?",
        "Where is the default check put before my rules? GroupCode rejects ~pilot. Why does the suffix skip the regex?",
        "Where does GroupCode put my rules in front of its built-in check? Why doesn't the suffix ~pilot need to match the regex?",
        "Why doesn't the suffix ~pilot have to match the regex? Where is the built-in check run after my rules in GroupCode?",
        "Where's GroupCode's built-in check inserted ahead of custom rules? Why can't the suffix ~pilot skip the usual regex?",
    ],
)
def test_unverified_directions_do_not_trigger_a_checkout(question):
    catalog, _ = _catalog()
    assert not catalog.source_paths_for(question, expected_commit=_SHA)


def test_a_literal_can_be_an_exact_name_without_exempting_arbitrary_endings():
    caller = _FILTER.replace("class AccessKey:", 'class AccessKey:\n    """A name field."""')
    catalog, texts = _catalog(caller, _ACCESS)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and local.shortlist(_SECOND, expected_commit=_SHA) == _FILES[::-1]
    query = _SECOND.replace("the name 'staff'", "a name ending in 'staff'").replace(
        "the pattern", "the name pattern"
    )
    assert not local.shortlist(query, expected_commit=_SHA)


def test_a_default_pattern_does_not_turn_the_second_clause_into_a_scheduling_request():
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_SHA)
    query = _QUERY.replace("regular expression", "default regex")
    assert local and local.shortlist(query, expected_commit=_SHA) == _FILES


def test_mentioning_users_in_a_docstring_does_not_make_them_the_actor():
    catalog, texts = _catalog(_FIELD.replace("A code field.", "A user code field."))
    question = _QUERY.replace(
        "is the default check inserted", "does the user insert the default check"
    )
    assert not catalog.source_paths_for(question, expected_commit=_SHA)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(question, expected_commit=_SHA)


def test_a_literal_outside_the_supported_character_set_cannot_match():
    catalog, _ = _catalog()
    assert not catalog.source_paths_for(_QUERY.replace("~pilot", "~pîlot"), expected_commit=_SHA)


_CONTRAST = (
    "Where does GroupCode arrange for its own check to run before my rules? "
    "I'm also trying to see why the field accepts values ending in ~sandbox "
    "even when the suffix doesn't match the usual pattern."
)


@pytest.mark.parametrize(
    ("query", "reverse"),
    [
        (_CONTRAST, False),
        (
            "Why does GroupCode accept a code ending in ~pilot even though the suffix fails to match the regex? "
            "Where is its own rule scheduled ahead of user rules?",
            True,
        ),
        (
            "Where does the field register its default check before custom rules, "
            "and why can GroupCode accept an input ending with ~pilot even if its suffix does not match the regular expression?",
            False,
        ),
        (
            "I’d like to understand why GroupCode accepts values ending in ~sandbox "
            "although the suffix doesn’t match the normal regex. "
            "Where does it put its own check before the rules I've supplied?",
            True,
        ),
    ],
)
def test_an_accepted_literal_and_failed_pattern_can_describe_the_exception(query, reverse):
    catalog, texts = _catalog(_FIELD, _RULE)
    assert catalog.source_paths_for(query, expected_commit=_SHA) == _FILES
    for reader in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert reader and reader.shortlist(query, expected_commit=_SHA) == (
            _FILES[::-1] if reverse else _FILES
        )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("its own", "my own"),
        ("its own", "its custom"),
        ("before my rules", "after my rules"),
        ("before my rules", "before automatic rules"),
        ("before my rules", "before my handlers"),
        ("the field", "the cache"),
        ("accepts", "rejects"),
        ("accepts", "doesn't accept"),
        ("values", "passwords"),
        ("ending in", "starting with"),
        ("~sandbox", "~Sandbox"),
        ("~sandbox", "~other"),
        ("~sandbox", "#sandbox"),
        ("the suffix", "the label"),
        ("doesn't match", "matches"),
        ("doesn't match", "must match"),
        ("doesn't match", "doesn't skip"),
        ("the usual pattern", "my pattern"),
        ("the usual pattern", "the label pattern"),
        ("I'm also trying to see", "I'm also trying to log"),
        ("even when", "only when"),
        ("even when", "before"),
        ("pattern.", "pattern and how to change it."),
    ],
)
def test_acceptance_cannot_replace_the_checked_subject_or_outcome(old, new):
    catalog, texts = _catalog(_FIELD, _RULE)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local and not local.shortlist(_CONTRAST.replace(old, new), expected_commit=_SHA)


@pytest.mark.parametrize(
    "word", ["class", "process", "pass", "witness", "address", "access", "glass", "business"]
)
def test_a_plural_can_name_an_input_documented_in_the_singular(word):
    rule = _RULE.replace("class GroupCode:\n", f'class GroupCode:\n    """Check a {word}."""\n')
    catalog, texts = _catalog(_FIELD, rule)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local
    for noun in (word, word + "es"):
        q = _CONTRAST.replace("values", noun)
        assert local.shortlist(q, expected_commit=_SHA) == _FILES
        assert not local.shortlist(q.replace(noun, "objects"), expected_commit=_SHA)
    assert not local.shortlist(_CONTRAST.replace("values", word[:-1]), expected_commit=_SHA)


@pytest.mark.parametrize("qualifier", ["the", "my", "the user-provided", "custom"])
def test_first_in_still_identifies_the_queue(qualifier):
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local
    q = _QUERY.replace("before custom rules", "first in " + qualifier + " rules")
    assert local.shortlist(q, expected_commit=_SHA) == _FILES
    assert not local.shortlist(q.replace(" rules", " steps"), expected_commit=_SHA)
    assert not local.shortlist(q.replace("first", "third"), expected_commit=_SHA)


_ADMITTED = (
    "A GroupCode field lets a code ending in ~pilot through. "
    "Where is its own rule inserted before my rules? What lets that suffix bypass the pattern?"
)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("lets a code", "doesn't let a code"),
        ("lets a code", "never lets a code"),
        ("lets a code", "might let a code"),
        ("through.", "through only on retry."),
        ("through.", "through?"),
        ("through.", "past."),
        ("in ~pilot through", "through ~pilot"),
        ("ending in", "starting with"),
        ("GroupCode field", "GroupCode cache"),
        ("a code", "a password"),
        ("~pilot", "~Pilot"),
        ("that suffix", "the label"),
        ("before my rules", "after my rules"),
        ("its own rule", "my own rule"),
        ("my rules", "my handlers"),
        ("What lets", "What stops"),
        ("bypass", "match"),
    ],
)
def test_an_observation_does_not_override_the_request_or_evidence(old, new):
    catalog, texts = _catalog(_FIELD, _RULE)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert old in _ADMITTED
    assert local and not local.shortlist(_ADMITTED.replace(old, new), expected_commit=_SHA)


def test_admission_needs_the_same_inserted_rule_and_exception():
    for owner, rule, expected in [
        (_FIELD, _RULE, _FILES),
        (_FIELD.replace("insert(0", "insert(1"), _RULE, ()),
        (_FIELD, _RULE.replace("suffix not in", "suffix in"), ()),
        (_FIELD, _RULE.replace("~", ":"), ()),
    ]:
        catalog, texts = _catalog(owner, rule)
        local = catalog.with_sources(texts, expected_commit=_SHA)
        assert local and local.shortlist(_ADMITTED, expected_commit=_SHA) == expected


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("exempt from", "checked against"),
        ("when", "only when"),
        ("field lets", "field doesn't let"),
        ("field lets", "field might let"),
        ("field lets", "cache lets"),
        ("ending with", "starting with"),
        ("a code", "a password"),
        ("the suffix", "the label"),
        ("~sandbox", "~other"),
        ("want to know", "want to change"),
        ("field runs", "field skips"),
        ("ahead of", "after"),
        ("my rules", "my hooks"),
    ],
)
def test_the_condition_and_indirect_question_keep_their_operands(old, new):
    catalog, texts = _catalog(_FIELD, _RULE)
    assert old in _CONDITIONAL
    query = _CONDITIONAL.replace(old, new)
    for reader in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert reader and not reader.shortlist(query, expected_commit=_SHA)


_LET_CONTRAST = (
    "Why does GroupCode let a code ending in ~pilot through even though its suffix "
    "does not match the pattern? Where is the default check put before user rules?"
)


@pytest.mark.parametrize(
    ("query", "description"),
    [
        (
            _ADMITTED.replace("A GroupCode field lets", "GroupCode cannot let"),
            "A code field that cannot be empty.",
        ),
        (
            _LET_CONTRAST.replace("GroupCode let", "GroupCode not let"),
            "A code field that must not be empty.",
        ),
        (
            _SCHEDULED.replace("a GroupCode field", "GroupCode not"),
            "A code field that must not be empty.",
        ),
        (
            _ADMITTED.replace("field lets", "might let"),
            "A code field that might be empty.",
        ),
        (
            _ADMITTED.replace("field lets", "sometimes lets"),
            "A code field that sometimes receives empty values.",
        ),
        (
            _ADMITTED.replace("field lets", "cache lets"),
            "A code field with a cache.",
        ),
    ],
)
def test_a_qualifier_in_the_owner_position_cannot_trigger_a_read(query, description):
    catalog, texts = _catalog(_FIELD.replace("A code field.", description))
    eager = catalog.with_sources(texts, expected_commit=_SHA)
    deferred = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected read"), expected_commit=_SHA
    )
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_SHA)
    assert not catalog.source_paths_for(query, expected_commit=_SHA)
    assert not deferred.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize("role", ["field", "validator", "filter"])
def test_a_verified_owner_can_let_through_a_value_that_does_not_match(role):
    catalog, texts = _catalog(_FIELD.replace("code field", "code " + role))
    local = catalog.with_sources(texts, expected_commit=_SHA)
    query = _LET_CONTRAST.replace("GroupCode let", f"the GroupCode {role} let")
    assert local and local.shortlist(query, expected_commit=_SHA) == _FILES[::-1]
    catalog, texts = _catalog()
    unsupported = catalog.with_sources(texts, expected_commit=_SHA)
    assert unsupported and not unsupported.shortlist(query, expected_commit=_SHA)


def _without_section(
    caller=_FORM, rule=_RULE, *, package='"Local checks."', extra="", mode="omitted"
):
    folder = _FILES[0].rsplit("/", 1)[0]
    sources = {_FILES[0]: caller, _FILES[1]: rule}
    if package is not None:
        sources[folder + "/__init__.py"] = package
    if extra:
        sources[folder + "/rules/__init__.py"] = extra
    if mode == "collision":
        sources["acme/__init__.py"] = ""
        sources["acme/rules.py"] = "GroupCode = str"
    files = [_file(p, s) for p, s in sources.items()]
    for row in files:
        del row["links"]
    if mode == "partial":
        files[-1]["links"] = []
    if mode == "malformed":
        files[0]["links"] = None
    if mode == "stale":
        files[0]["declarations"][1]["end_line"] -= 1
    listing = dict(
        files=files, total=len(files), truncated=False, as_of={"commit": _SHA, "status": "fresh"}
    )
    cat = from_files(
        "org",
        "code-one",
        listing,
        include_links=mode != "disabled",
        path_prefix="src/" if mode == "prefix" else "",
    )
    assert cat and not cat._links
    return cat, sources


@pytest.mark.parametrize(
    "caller,rule,query,expected",
    [
        (_FORM, _RULE, _QUERY, _FILES),
        (_FORM.replace("from acme", "from ."), _RULE, _QUERY, _FILES),
        (_FILTER, _ACCESS, _SECOND, _FILES[::-1]),
    ],
)
def test_omitted_links_can_be_checked_against_a_local_import_and_direct_constructor(
    caller, rule, query, expected
):
    catalog, sources = _without_section(caller, rule)
    reads = []

    def read(commit, paths):
        reads.append((commit, paths))
        return sources

    kw = dict(expected_commit=_SHA)
    assert not catalog.shortlist(query, **kw)
    local = catalog.with_sources(sources, **kw)
    lazy = catalog.defer_sources(read, **kw)
    assert local and lazy
    assert not lazy.shortlist(query, expected_commit="e" * 40) and not reads
    assert catalog.source_paths_for(query, **kw) == tuple(sources)
    for loader in (local, lazy, lazy):
        assert loader.shortlist(query, **kw) == expected
    assert reads == [(_SHA, tuple(sources))]
    assert not catalog._links


@pytest.mark.parametrize(
    "options",
    [
        {"mode": "partial"},
        {"mode": "malformed"},
        {"mode": "disabled"},
        {"mode": "prefix"},
        {"package": None},
        {"extra": "from other import GroupCode"},
    ],
)
def test_a_partial_or_disabled_link_listing_cannot_start_a_repair(options):
    catalog, sources = _without_section(**options)
    kw = dict(expected_commit=_SHA)
    assert not catalog.source_paths_for(_QUERY, **kw)
    local = catalog.with_sources(sources, **kw)
    assert local and not local.shortlist(_QUERY, **kw)


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "stale"},
        {"package": "from another import rules"},
        {"package": "from another import *"},
        {"package": "def __getattr__(key): return alternate"},
        {"package": "rules = other"},
        {"caller": _FORM.replace("from acme", "from other")},
        {"caller": _FORM.replace("builtin.GroupCode()", "factory.GroupCode()")},
        {"caller": _FORM.replace("insert(0", "insert(1")},
        {"caller": _FORM.replace("builtin.GroupCode()", "builtin.GroupCode")},
        {"rule": _RULE.replace("not in", "in")},
        {"rule": _RULE.replace("'pilot'", "'remote'")},
    ],
)
def test_omitted_links_still_require_the_exact_call_and_both_bodies(change):
    catalog, sources = _without_section(**change)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize(
    "statement",
    [
        "setattr(builtin, 'GroupCode', other)",
        "delattr(builtin, 'GroupCode')",
        "builtin.__dict__['GroupCode'] = other",
        "vars(builtin)['GroupCode'] = other",
        "builtin.GroupCode.__call__ = other",
        "builtin.GroupCode = other",
    ],
)
def test_an_explicit_override_can_change_the_imported_constructor(statement):
    catalog, sources = _without_section(caller=_FORM + "\n" + statement + "\n")
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize(
    "extra",
    [
        "class Configure:\n    builtin.GroupCode = str",
        "def install():\n    builtin.GroupCode = str\ninstall()",
        "class Remove:\n    del builtin.GroupCode",
        "class Update:\n    builtin.GroupCode.__call__ = alternative",
        "def override():\n    builtin.GroupCode.FORMAT = other\noverride()",
    ],
)
def test_a_nested_statement_can_replace_a_module_attribute(extra):
    catalog, sources = _without_section(caller=_FORM + "\n" + extra + "\n")
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


def test_a_competing_package_blocks_only_the_absolute_import():
    for caller, expected in ((_FORM, ()), (_FORM.replace("from acme", "from ."), _FILES)):
        catalog, sources = _without_section(caller=caller, mode="collision")
        local = catalog.with_sources(sources, expected_commit=_SHA)
        assert local and local.shortlist(_QUERY, expected_commit=_SHA) == expected


def test_a_recorded_call_ignores_an_unrelated_instance_field():
    text = _FORM + "\nclass Other:\n    def __init__(self): self.FORMAT = 'text'\n"
    catalog, sources = _catalog(caller=text)
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and local.shortlist(_QUERY, expected_commit=_SHA) == _FILES


@pytest.mark.parametrize("target", ["caller", "validator"])
def test_a_module_binding_can_be_replaced_from_a_setup_function(target):
    symbol = "builtin" if target == "caller" else "GroupCode"
    source = _FORM if target == "caller" else _RULE
    source += f"\ndef install():\n    global {symbol}\n    {symbol} = other\ninstall()\n"
    catalog, sources = _without_section(**{("caller" if target == "caller" else "rule"): source})
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize("mapping", ["globals", "locals"])
def test_module_dictionary_writes_can_replace_a_constructor(mapping):
    catalog, sources = _without_section(rule=_RULE + f"\n{mapping}()['GroupCode'] = str\n")
    local = catalog.with_sources(sources, expected_commit=_SHA)
    assert local and not local.shortlist(_QUERY, expected_commit=_SHA)


def test_writes_in_attribute_receivers_still_bind_in_the_surrounding_scope() -> None:
    module = ast.parse(
        "(entry := lookup()).record.name = item.name\n"
        "del (cache := entry.storage).key\n"
        "def send(item: object = (hint := entry.type)):\n"
        "    item.name = 1\n"
    )
    variables = {"entry": 1, "cache": 1, "send": 1, "hint": 1}
    assert _bindings(module) == {**variables, "name": 1, "key": 1}
    assert _bindings(module, namespace_only=True) == variables


def test_annotation_targets_can_evaluate_assignments_without_binding_a_bare_name() -> None:
    module = ast.parse("name: str\n(other := value).tag: int\nitems[(index := 0)]: str\n")
    assert _bindings(module, namespace_only=True) == {"other": 1, "index": 1}
