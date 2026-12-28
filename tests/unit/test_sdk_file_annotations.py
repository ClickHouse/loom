"""A field's annotation may be checked outside its declaration."""

from __future__ import annotations

import re
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files
from loom.file_selection import shortlist

_COMMIT = "e" * 40
_RULE = "src/filter/Check.java"
_LIMIT = "src/rules/Ceiling.java"
_MARKER = """package rules;
import java.lang.annotation.Retention;
import java.lang.annotation.RetentionPolicy;
import java.lang.annotation.Target;
import java.lang.annotation.ElementType;

@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.FIELD, ElementType.TYPE})
public @interface Ceiling {
    double value();
}
"""
_SOURCE = """package filter;
import java.lang.reflect.Field;
import rules.Ceiling;
import rules.Floor;

public final class Check {
    private double priority = 0;

    private boolean reject(Field member) {
        return !accepts(member.getAnnotation(Ceiling.class), member.getAnnotation(Floor.class));
    }

    private boolean accepts(Ceiling high, Floor low) {
        return under(high) && over(low);
    }

    private boolean under(Ceiling rule) {
        if (rule != null) {
            double limit = rule.value();
            return priority < limit;
        }
        return true;
    }

    private boolean over(Floor rule) {
        return rule == null || priority >= rule.value();
    }
}
"""
_REPORT = (
    "A field marked with @Ceiling(5) is omitted when the priority is 5. "
    "Where is the exclusive upper bound checked?"
)
_ASK = "Where is the inclusive lower bound on priority enforced for fields annotated with @Floor?"


@pytest.mark.parametrize(
    "definition",
    [
        "Where is the Floor annotation declared?",
        "Could you tell me which Java file defines the inclusive lower priority bound annotation @Floor?",
        "Could you show me which file defines the inclusive lower priority bound @Floor?",
        "Can you tell me where @Floor is defined for an inclusive lower priority bound?",
        "Please show me where the inclusive lower priority bound annotation @Floor is declared.",
        "Which Java file defines the inclusive lower priority bound annotation @Floor?",
        "Which file defines the inclusive lower priority bound @Floor?",
        "Where is the @Floor annotation for an inclusive lower priority bound defined?",
        "Where is @Floor, the inclusive lower priority bound, defined?",
        "Which Java file declares @Floor, used for an inclusive lower bound?",
        "Which file defines the @Floor annotation for an inclusive lower bound?",
        "Where is the inclusive lower bound annotation @Floor defined?",
        "Where is the inclusive lower priority bound annotation @Floor defined?",
        "Where is the inclusive lower priority limit @Floor defined?",
        "Which Java file declares @Floor, used for a checked field bound?",
        "Which file declares @Floor, the lower bound enforced on a field?",
        "Where is @Floor defined for the lower bound checked on each field?",
        "Where is the @Floor annotation declared for a checked field bound?",
    ],
)
def test_the_preview_does_not_treat_a_named_annotation_as_its_field_check(definition):
    path = "src/rules/Floor.java"
    row = dict(
        path=path,
        symbol="src.rules.Floor::Floor",
        kind="interface",
        via="both",
        granularity="preview",
        elided=False,
        start_line=8,
        end_line=11,
        body="8\t@Target(ElementType.FIELD)\n9\tpublic @interface Floor {\n",
        next="code.read expected_commit=" + _COMMIT,
    )
    preview = dict(as_of=dict(status="fresh", commit=_COMMIT), retrieval_risk="low", results=[row])
    assert shortlist(definition, "ns", preview) == (path,)
    assert not shortlist(_ASK, "ns", preview)


def _catalog(
    source: str = _SOURCE,
    marker: str = _MARKER,
    extra: str = "",
    tier: str = "treesitter",
    marker_name: str = "Ceiling",
) -> tuple[FileCatalog, dict[str, str]]:
    texts = {
        _LIMIT.replace("Ceiling", marker_name): marker.replace("Ceiling", marker_name),
        "src/rules/Floor.java": _MARKER.replace("Ceiling", "Floor"),
        _RULE: source.replace("Ceiling", marker_name),
    }
    if extra:
        texts["src/other/CheckAgain.java"] = extra
    rows = []
    for path, text in texts.items():
        stem = path.split("/")[-1][:-5]
        module = path[:-5].replace("/", ".") + "::" + stem
        lines = text.splitlines()
        declarations = []
        for i, line in enumerate(lines, 1):
            method = re.fullmatch(r"    (?:private boolean|public \w+) (\w+)\(.*\) \{", line)
            if method:
                kind, name, qualified = "function", method[1], module + "." + method[1]
                end = lines.index("    }", i) + 1
            elif line.startswith(("public final class", "@Retention(")):
                kind = "class" if "class" in line else "interface"
                name, qualified, end = stem, module, len(lines)
            else:
                continue
            declarations.append(
                dict(
                    kind=kind,
                    name=name,
                    qualified_name=qualified,
                    start_line=i,
                    end_line=end,
                    tier=tier,
                )
            )
        rows.append(
            dict(
                path=path,
                indexed_commit=_COMMIT,
                declarations=declarations,
                loc=text.count("\n") + 1,
                size_bytes=len(text.encode()),
            )
        )
    reply: dict[str, Any] = dict(
        files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_COMMIT)
    )
    catalog = from_files("org", "ns", reply, extension=".java")
    assert catalog is not None
    return catalog, texts


@pytest.mark.parametrize("query", [_REPORT, _ASK, _ASK.replace("@Floor", "@Floor(6.5)")])
def test_field_annotation_follows_the_typed_argument_to_its_bound(query):
    catalog, texts = _catalog()
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(texts)
    local = catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(query, expected_commit="b" * 40)
    assert local.shortlist(query, expected_commit=_COMMIT) == (_RULE,)


def test_a_single_annotation_can_be_checked_without_an_aggregate():
    source = _SOURCE.replace(
        "accepts(member.getAnnotation(Ceiling.class), member.getAnnotation(Floor.class))",
        "under(member.getAnnotation(Ceiling.class))",
    )
    catalog, texts = _catalog(source)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_REPORT, expected_commit=_COMMIT) == (_RULE,)
    assert not local.shortlist(_ASK, expected_commit=_COMMIT)


def test_a_decimal_annotation_argument_requires_a_floating_point_value():
    catalog, texts = _catalog(_SOURCE.replace("double", "int"), _MARKER.replace("double", "int"))
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_REPORT, expected_commit=_COMMIT) == (_RULE,)
    assert not local.shortlist(_REPORT.replace("5", "5.1"), expected_commit=_COMMIT)


@pytest.mark.parametrize("setting", ["-2.0d", "5.0d"])
def test_a_field_predicate_may_share_the_aggregate_with_a_class_check(setting):
    source = (
        _SOURCE.replace(
            "    private double",
            f"    private static final double UNSET = {setting};\n    private double",
        )
        .replace("return !accepts", "return priority != Check.UNSET && !accepts")
        .replace(
            "    private boolean accepts",
            "    private boolean filterClass(Class<?> type) {\n"
            "        return !accepts(type.getAnnotation(Ceiling.class), type.getAnnotation(Floor.class));\n"
            "    }\n    private boolean accepts",
        )
    )
    catalog, texts = _catalog(source)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_REPORT, expected_commit=_COMMIT) == (
        (_RULE,) if setting.startswith("-") else ()
    )
    assert all(type(k) is bytes for k in local._bounds)
    assert "UNSET" not in repr(local)


@pytest.mark.parametrize(
    "query",
    [
        _REPORT.replace("exclusive", "inclusive"),
        _REPORT.replace("upper", "lower"),
        _ASK.replace("lower", "upper"),
        _ASK.replace("inclusive", "exclusive"),
        _ASK.replace("priority", "deadline"),
        _REPORT.replace("5)", "6)"),
        _REPORT.replace("omitted", "included"),
        _REPORT.replace("field", "type"),
        _REPORT.replace("Ceiling", "Floor"),
        _REPORT.replace("bound", "retention"),
        _REPORT.replace("checked", "declared"),
        _REPORT.replace("field", "test field"),
        _ASK.replace("?", " and what assigns the default?"),
    ],
)
def test_selection_never_reverses_the_bound_or_substitutes_another_target(query):
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "change",
    [
        dict(tier="scip"),
        dict(marker=_MARKER.replace("@interface", "interface")),
        dict(marker=_MARKER.replace("FIELD", "METHOD")),
        dict(marker=_MARKER.replace("RUNTIME", "SOURCE")),
        dict(marker=_MARKER.replace("double value", "double threshold")),
        dict(source=_SOURCE.replace("rules.Ceiling", "other.Ceiling")),
        dict(source=_SOURCE.replace("java.lang.reflect.Field", "other.Field")),
        dict(source=_SOURCE.replace("Field member", "Class<?> member")),
        dict(source=_SOURCE.replace("member.getAnnotation(Ceiling", "other.getAnnotation(Ceiling")),
        dict(source=_SOURCE.replace("Ceiling.class", "dynamic")),
        dict(source=_SOURCE.replace("Ceiling high", "Floor high")),
        dict(source=_SOURCE.replace("under(high)", "under(low)")),
        dict(source=_SOURCE.replace("under(high)", "!under(high)")),
        dict(source=_SOURCE.replace("&& over(low)", "&& false")),
        dict(
            source=_SOURCE.replace(
                "    private boolean accepts",
                "    private boolean filterClass(Class<?> x, Field suffix) {\n"
                "        return suffix.getAnnotation(Ceiling.class) == null;\n"
                "    }\n    private boolean accepts",
            )
        ),
        dict(source=_SOURCE.replace("!accepts(", "priority != 5 && !accepts(")),
        dict(
            source=_SOURCE.replace(
                "    private double",
                "    public boolean backup(Field other) {return other.getAnnotation(Ceiling.class) != null;}\n    private double",
            )
        ),
        dict(
            source=_SOURCE.replace(
                "    private boolean under",
                "    Object nested = new Object() {\n    private boolean under",
            ).replace("    private boolean over", "    };\n    private boolean over")
        ),
        dict(source=_SOURCE.replace("rule.value()", "another.value()")),
        dict(source=_SOURCE.replace("priority < limit", "priority <= limit")),
        dict(source=_SOURCE.replace("priority < limit", "deadline < limit")),
        dict(source=_SOURCE.replace("return priority", "limit++; return priority")),
        dict(source=_SOURCE.replace("private double priority", "private double rank")),
        dict(
            source=_SOURCE.replace("private boolean under", "/* private boolean under").replace(
                "private boolean over", "*/ private boolean over"
            )
        ),
        dict(
            extra="class Other { boolean use(){return target.getAnnotation(Ceiling.class) != null;} }"
        ),
    ],
)
def test_disconnected_ambiguous_or_unsupported_source_leaves_live_search_available(change):
    catalog, texts = _catalog(**change)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REPORT, expected_commit=_COMMIT)


def test_annotations_use_the_checked_source_even_when_a_loader_changes():
    catalog, texts = _catalog(_SOURCE.replace("priority < limit", "priority <= limit"))

    class Changing(dict):
        reads = 0

        def __getitem__(self, path):
            if path == _RULE:
                self.reads += 1
                if self.reads > 1:
                    return _SOURCE
            return super().__getitem__(path)

    source = Changing(texts)
    local = catalog.with_sources(source, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REPORT, expected_commit=_COMMIT)
    assert source.reads == 1


@pytest.mark.parametrize(
    "reader", ["getDeclaredAnnotation", "getAnnotationsByType", "getDeclaredAnnotationsByType"]
)
def test_other_reflection_lookups_are_also_possible_consumers(reader):
    extra = (
        _SOURCE.replace("package filter;", "package other;")
        .replace("Check {", "CheckAgain {")
        .replace("getAnnotation", reader)
    )
    if reader.endswith("ByType"):
        extra = extra.replace(".class)", ".class)[0]")
    catalog, texts = _catalog(extra=extra)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REPORT, expected_commit=_COMMIT)


def test_an_annotation_and_a_homonym_are_not_a_pair_of_field_checks():
    query = _REPORT.replace("Ceiling", "UpperLimit").replace("priority", "maxPriority")
    source = _SOURCE.replace("priority", "maxPriority")
    extra = """package other;
public final class CheckAgain {
    private boolean maxPriority() {
        return false;
    }
}
"""
    catalog, texts = _catalog(source, extra=extra, marker_name="UpperLimit")
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == (_RULE,)


@pytest.mark.parametrize("token", ["Ceiling", "getAnnotation"])
def test_a_unicode_escape_cannot_hide_a_competing_reader(token):
    extra = (
        _SOURCE.replace("package filter;", "package other;")
        .replace("Check {", "CheckAgain {")
        .replace(token, rf"\u{ord(token[0]):04x}" + token[1:])
    )
    catalog, texts = _catalog(extra=extra)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REPORT, expected_commit=_COMMIT)


_MEASURE = "Setting the priority to exactly 5.0 causes my field marked @Ceiling(5) to disappear."
_ACTION = "Where is the upper priority bound made exclusive?"


def _check_measurement(q, *, expected=()):
    catalog, texts = _catalog()
    current = catalog.with_sources(texts, expected_commit=_COMMIT)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT)
    assert current and lazy
    if expected:
        assert catalog.source_paths_for(q, expected_commit=_COMMIT)
        assert not catalog.shortlist(q, expected_commit=_COMMIT)
    for select in (current.shortlist, lazy.shortlist):
        assert not select(q, expected_commit="b" * 40)
        assert select(q, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize(
    "measurement",
    [
        _MEASURE,
        _MEASURE.replace("causes", "makes").replace("to disappear", "disappear"),
        _MEASURE.replace("causes", "leaves").replace("to disappear", "hidden"),
        _MEASURE.replace("Setting the priority to exactly 5.0 causes", "A priority of 5 causes"),
        "A field marked @Ceiling(5.00) disappears when the configured priority is 5.",
        "With priority set to 5, a field marked @Ceiling(5.0) is missing.",
    ],
)
@pytest.mark.parametrize(
    "ask",
    [
        _ACTION,
        "Where is the exclusive upper bound enforced?",
        "Which rule makes the upper bound on priority exclusive?",
        "Could you tell me where the upper priority limit is enforced as exclusive?",
    ],
)
@pytest.mark.parametrize("first", [True, False])
def test_boundary_is_grounded_in_an_equal_measurement(ask, measurement, first):
    _check_measurement(
        " ".join([ask, measurement] if first else [measurement, ask]), expected=(_RULE,)
    )


_OBSERVED = (
    "With the priority set to exactly 5.0, my @Ceiling(5) field disappears. "
    "Which check makes that upper bound exclusive?"
)


@pytest.mark.parametrize(
    "query",
    [
        _OBSERVED,
        "At priority 3.5, the @Floor(3.5) field appears. "
        "Which rule enforces this inclusive lower limit on priority?",
        "Where is that exclusive upper bound checked? " + _MEASURE,
    ],
)
def test_a_check_can_refer_to_an_observed_threshold(query):
    _check_measurement(query, expected=(_RULE,))


@pytest.mark.parametrize(
    "query",
    [
        _OBSERVED.replace("5.0", "5.1"),
        _OBSERVED.replace("upper", "lower"),
        _OBSERVED.replace("exclusive", "inclusive"),
        _OBSERVED.replace("disappears", "appears"),
        _OBSERVED.replace("upper bound", "upper height bound"),
        _OBSERVED.replace("disappears", "disappears after a restart"),
        _OBSERVED.replace("that", "not that"),
        _ASK.replace("the inclusive", "this inclusive"),
    ],
)
def test_a_reference_to_a_threshold_needs_the_same_measured_effect(query):
    _check_measurement(query)


def test_an_inclusive_lower_bound_keeps_the_field_at_the_threshold():
    q = (
        (_ACTION + " " + _MEASURE)
        .replace("exclusive", "inclusive")
        .replace("upper", "lower")
        .replace("Ceiling", "Floor")
        .replace("disappear", "appear")
    )
    _check_measurement(q, expected=(_RULE,))


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("5.0", "5.01"),
        ("5.0", "05"),
        ("5.0", "-5.0"),
        ("(5)", "(5.5)"),
        ("5.0", "5 + 0"),
        ("exactly", "almost"),
        ("exclusive", "inclusive"),
        ("exclusive", "not exclusive"),
        ("exclusive", "exclusive and where is the result stored"),
        ("upper", "lower"),
        ("priority bound", "height bound"),
        ("the priority to", "the height to"),
        ("upper priority", "upper priority priority"),
        ("bound made exclusive", "bound enforced for height as exclusive"),
        ("my field", "my method"),
        ("field marked", "field not marked"),
        ("causes", "never causes"),
        ("disappear", "appear"),
        ("marked @Ceiling", "marked @Floor"),
        ("disappear", "disappear in tests"),
        ("Setting", "Which routine is setting"),
        ("@Ceiling", "@Example"),
        ("5.0", "5.0 or 6"),
        ("disappear.", "disappear?"),
    ],
)
def test_a_second_direction_property_or_role_cannot_be_ignored(a, b):
    pair = _ACTION + " " + _MEASURE
    assert a in pair
    _check_measurement(pair.replace(a, b))


def test_an_annotation_declaration_is_not_the_only_result_for_a_qualified_bound():
    path = "src/rules/Ceiling.java"
    row = dict(
        path=path,
        symbol="src.rules.Ceiling::Ceiling",
        kind="interface",
        via="both",
        granularity="preview",
        elided=False,
        start_line=8,
        end_line=11,
        body="8\t@Target(ElementType.FIELD)\n9\tpublic @interface Ceiling {\n",
        next="code.read expected_commit=" + _COMMIT,
    )
    preview = dict(as_of=dict(status="fresh", commit=_COMMIT), retrieval_risk="low", results=[row])
    assert not shortlist(_ACTION + " " + _MEASURE, "ns", preview)
    assert shortlist(
        "Where is @Ceiling defined for an exclusive upper priority bound?", "ns", preview
    ) == (path,)


_CONFIG = """package other;
import filter.Check;
public final class CheckAgain {
    private Check check = new Check();
    public CheckAgain setPriority(double priority) {
        check = check.withPriority(priority);
        return this;
    }
}
"""
_RANGE = _SOURCE.replace(
    "    private boolean reject",
    """    public Check withPriority(double priority) {
        this.priority = priority;
        return this;
    }

    private boolean reject""",
)
_EQUAL = (
    "Using CheckAgain.setPriority(7.5), a field with @Ceiling(7.50) is excluded "
    "but one marked @Floor(7.5) is present."
)
_CHECKS = "Where are the checks that determine which limit includes the field?"


@pytest.mark.parametrize(
    "query",
    [
        _EQUAL + " " + _CHECKS,
        "Where are the boundary comparisons made? "
        "With CheckAgain.setPriority(3), my @Floor(3.0) field appears "
        "while a field annotated with @Ceiling(3) disappears.",
        "At priority 4, a field marked @Floor(4) is included but one with @Ceiling(4) is skipped. "
        "Which method checks both bounds?",
    ],
)
def test_a_report_can_contrast_both_ends_of_a_field_range(query):
    catalog, texts = _catalog(_RANGE, extra=_CONFIG)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(texts)
    for local in (
        catalog.with_sources(texts, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT),
    ):
        assert local
        assert local.shortlist(query, expected_commit=_COMMIT) == (_RULE,)
        assert not local.shortlist(query, expected_commit="b" * 40)


def test_the_setter_and_named_annotation_are_context_for_the_comparison():
    query = (_EQUAL + " " + _CHECKS).replace("Ceiling", "UpperLimit")
    catalog, texts = _catalog(_RANGE, extra=_CONFIG, marker_name="UpperLimit")
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) == (_RULE,)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("setPriority(7.5)", "setPriority(7)"),
        ("CheckAgain", "WrongClass"),
        ("setPriority", "setOther"),
        ("@Floor(7.5)", "@Floor(7.6)"),
        ("@Floor(7.5)", "@Floor"),
        ("@Floor", "@Ceiling"),
        ("@Ceiling", "@Unknown"),
        ("is excluded", "is included"),
        ("one marked", "a method marked"),
        ("one marked", "one not marked"),
        ("is present", "is present in tests"),
        (_CHECKS, "Where are the annotation declarations?"),
        (_CHECKS, "Which method assigns the priority?"),
        ("the field?", "the field and what sets priority?"),
    ],
)
def test_a_setter_and_both_observations_must_describe_one_comparison(before, after):
    query = _EQUAL + " " + _CHECKS
    assert before in query
    catalog, texts = _catalog(_RANGE, extra=_CONFIG)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query.replace(before, after), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "source",
    [
        _RANGE.replace("priority < limit", "priority <= limit"),
        _RANGE.replace("priority >= rule", "priority > rule"),
        _RANGE.replace("priority >= rule", "priority <= rule"),
        _RANGE.replace("priority >= rule", "rank >= rule").replace(
            "private double priority", "private double rank;\n    private double priority"
        ),
        _RANGE.replace("rules.Floor", "other.Floor"),
        _RANGE.replace(
            "return !accepts(member.getAnnotation(Ceiling.class), member.getAnnotation(Floor.class));",
            "return !under(member.getAnnotation(Ceiling.class));\n    }\n"
            "    private boolean second(Field member) {\n"
            "        return !over(member.getAnnotation(Floor.class));",
        ),
    ],
)
def test_the_two_comparisons_must_be_opposite_bounds_of_one_predicate(source):
    catalog, texts = _catalog(source, extra=_CONFIG)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_EQUAL + " " + _CHECKS, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("source", "config"),
    [
        (_RANGE, _CONFIG.replace("double priority", "String priority")),
        (_RANGE, _CONFIG.replace("filter.Check", "unrelated.Check")),
        (_RANGE, _CONFIG.replace("withPriority(priority)", "withPriority(0)")),
        (_RANGE, _CONFIG.replace("withPriority", "withRank")),
        (_RANGE, _CONFIG.replace("check = check.", "// check = check.")),
        (_RANGE.replace("this.priority = priority", "this.priority = 0"), _CONFIG),
    ],
)
def test_the_named_api_has_to_set_the_compared_property(source, config):
    catalog, texts = _catalog(source, extra=config)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_EQUAL + " " + _CHECKS, expected_commit=_COMMIT)


def test_a_direct_setter_can_control_a_range_with_the_opposite_open_end():
    source = (
        _RANGE.replace("withPriority", "setPriority")
        .replace("priority < limit", "priority <= limit")
        .replace("priority >= rule", "priority > rule")
    )
    query = _EQUAL.replace("CheckAgain", "Check") + " " + _CHECKS
    catalog, texts = _catalog(source)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reversed_effect = query.replace("is excluded", "is visible").replace("is present", "is hidden")
    assert local.shortlist(reversed_effect, expected_commit=_COMMIT) == (_RULE,)


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("priority < 0 || Double.isInfinite(priority)", (_RULE,)),
        ("priority > 0", ()),
        ("priority < 10", ()),
    ],
)
def test_a_guard_must_allow_the_observed_value_before_copying_the_setting(condition, expected):
    guarded = _CONFIG.replace(
        "        check =",
        f"        if ({condition}) {{\n"
        '            throw new IllegalArgumentException("Invalid priority");\n'
        "        }\n        check =",
    )
    source = _RANGE.replace(
        "    public Check withPriority",
        "    public Check clone() {\n        return new Check();\n    }\n    public Check withPriority",
    ).replace(
        "this.priority = priority;\n        return this;",
        "Check copy = clone();\n        copy.priority = priority;\n        return copy;",
    )
    catalog, texts = _catalog(source, extra=guarded)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_EQUAL + " " + _CHECKS, expected_commit=_COMMIT) == expected
