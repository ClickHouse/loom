"""Connect an initial package value to the condition that changes its effect."""

from __future__ import annotations

import sys
from dataclasses import replace

import pytest
from loom.file_sources import SourceCatalog

from tests.unit import test_sdk_file_linked_preview as preview
from tests.unit import test_sdk_file_question_candidates as questions
from tests.unit.test_sdk_file_query_values import _REV, _catalog

_SETTING = """package dispatch

import "time"

// RetryInterval sets how long shipment retries wait on Linux.
// Set it to zero to enter the rescheduling queue.
var RetryInterval = 15 * time.Second
"""
_READER = """//go:build linux
// +build linux

package dispatch

import "time"

func retry() {
    if RetryInterval > 0 {
        time.Sleep(RetryInterval)
    } else {
        println("Enter a delivery slot")
    }
}
"""
_QUERY = (
    "Our Linux worker pauses before retrying a shipment. How long is the default interval? "
    "If I set it to zero, why do I enter a delivery slot?"
)
_INTERVAL = _SETTING.replace(
    "sets how long shipment retries wait", "sets the interval between shipment retries"
)

_COUNT = """package dispatch

// AttemptLimit sets the maximum number of attempts for a parcel.
// A zero limit cancels further retries.
var AttemptLimit = 5
"""
_APPLY = """package dispatch

func process() {
    if AttemptLimit == 0 {
        println("Cancel delivery")
    } else {
        attempt(AttemptLimit)
    }
}
"""
_NUMERIC = (
    "The parcel stays in the queue. What is the default number of attempts? "
    "If I set it to zero, why does delivery cancel?"
)
_PAIR = ("board.go", "reading.go")
_LIMIT = """package billing

func settle(invoice Invoice, account Account, limit int) int {
    balance := invoice.balance
    if invoice.overdue && account.credit < limit {
        invoice.skipTransfer = true
        return account.credit
    }
    return balance
}
"""
_LIMIT_QUERY = questions._REPORT.replace("account credit", "default account credit").replace(
    "Why does", "If I set it to zero, why does"
)


def _local(
    setting: str = _SETTING, reader: str = _READER, *, extra: str = "", old: str = ""
) -> SourceCatalog:
    catalog, texts = _catalog(setting, reader, linked=False, extra=extra, old=old)
    source = catalog.with_sources(texts, expected_commit=_REV)
    assert source
    return source


@pytest.mark.parametrize(
    ("setting", "reader", "query"),
    [
        (_SETTING, _READER, _QUERY),
        (_INTERVAL, _READER, _QUERY),
        (_INTERVAL, _READER, _QUERY.replace("default interval", "default delay")),
        (_COUNT, _APPLY, _NUMERIC),
        (_COUNT.replace("\n", "\r\n"), _APPLY.replace("\n", "\r\n"), _NUMERIC),
        (
            _SETTING,
            _READER.replace(
                "    if RetryInterval", "    if ready() {\n        log()\n    if RetryInterval"
            )
            + "}\n",
            _QUERY.replace("default interval", "default retry delay"),
        ),
        (
            _SETTING,
            _READER.replace("> 0", "!= 0"),
            _QUERY.replace("I set it to zero", "we change the setting to 0"),
        ),
    ],
)
def test_both_questions_require_the_default_and_the_guarded_read(
    setting: str, reader: str, query: str
) -> None:
    catalog, texts = _catalog(setting, reader, linked=False)
    assert not catalog.shortlist(query, expected_commit=_REV)
    assert catalog.source_paths_for(query, expected_commit=_REV) == _PAIR
    eager = catalog.with_sources(texts, expected_commit=_REV)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_REV)
    assert eager and lazy
    for index in eager, lazy:
        assert not index.shortlist(query, expected_commit="a" * 40)
        assert index.shortlist(query, expected_commit=_REV) == _PAIR


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("Linux", "portable"),
        _QUERY.replace("Linux", "Windows"),
        _QUERY.replace("Linux", "Linux and Windows"),
        _QUERY.replace("Linux", "non-Linux"),
        _QUERY.replace("interval?", "interval on Windows?"),
        _QUERY.replace("How long is the default interval", "Which default color is chosen"),
        _QUERY.replace("default interval", "default warranty"),
        _QUERY.replace("default interval", "default shutdown timeout"),
        _QUERY.replace("default interval", "default"),
        _QUERY.replace("default interval", "default shipment"),
        _QUERY.replace("default", "second"),
        _QUERY.replace("zero", "ten"),
        _QUERY.replace("enter", "change"),
        _QUERY.replace("it to zero", "the price to zero"),
        _QUERY.replace("zero", "zero or ten"),
        _QUERY.replace("set it", "do not set it"),
        _QUERY.replace("default interval", "default interval in the tests"),
        _QUERY.replace("delivery slot?", "delivery slot, one file only?"),
        _QUERY.replace("shipment.", "shipment. Read only settings."),
    ],
)
def test_unrelated_platform_actions_or_scope_do_not_pick_a_pair(query: str) -> None:
    assert not _local().shortlist(query, expected_commit=_REV)


def test_a_duration_synonym_cannot_supply_an_unrelated_operation() -> None:
    query = _QUERY.replace("default interval", "default shutdown delay")
    assert not _local(_INTERVAL).shortlist(query, expected_commit=_REV)


def test_a_duration_synonym_needs_a_time_word_in_the_declaration() -> None:
    setting = _INTERVAL.replace("RetryInterval", "RetryWindow").replace("interval", "gap")
    reader = _READER.replace("RetryInterval", "RetryWindow")
    query = _QUERY.replace("default interval", "default delay")
    assert not _local(setting, reader).shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize("extension", [".go", ""])
def test_a_recognized_go_setting_needs_a_verified_pair_before_ranking(extension: str) -> None:
    local = _local(_LIMIT, "package billing\nfunc other() {}\n")
    local = replace(local, catalog=replace(local.catalog, extension=extension))
    assert not local.shortlist(_LIMIT_QUERY, expected_commit=_REV)
    for query in (_LIMIT_QUERY.replace("default ", ""), _LIMIT_QUERY.replace("zero", "ten")):
        assert local.shortlist(query, expected_commit=_REV) == ("board.go",)


def test_the_same_questions_can_rank_a_non_go_implementation() -> None:
    local = preview._catalog(text=questions._LOCAL, linked=False)
    assert local.shortlist(_LIMIT_QUERY, expected_commit=local.catalog.commit) == (
        questions._OWNER,
    )


@pytest.mark.parametrize("name", ["RetryInterval", "shipment.Unrelated", "wrong_limit"])
def test_a_setting_pair_must_account_for_the_observed_identifier(name: str) -> None:
    query = _NUMERIC.replace("parcel", f"parcel with {name} set")
    assert not _local(_COUNT, _APPLY).shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    ("name", "call"),
    [
        ("AttemptLimit", "attempt"),
        ("shipment.Attempt", "shipment.Attempt"),
        ("retry_order", "retry_order"),
    ],
)
def test_a_setting_pair_can_explain_a_matching_identifier(name: str, call: str) -> None:
    query = _NUMERIC.replace("parcel", f"parcel with {name} set")
    local = _local(_COUNT, _APPLY.replace("attempt(", call + "("))
    assert local.shortlist(query, expected_commit=_REV) == _PAIR


def test_a_comment_literal_or_third_file_cannot_supply_the_observed_name() -> None:
    query = _NUMERIC.replace("parcel", "parcel with RetryInterval set")
    local = _local(
        _COUNT + "// RetryInterval\n",
        _APPLY.replace("Cancel delivery", "Cancel delivery RetryInterval"),
        extra="package dispatch\nvar RetryInterval = 30\n",
    )
    assert not local.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("linux", "!linux"),
        ("//go:build", "// go:build"),
        ("linux", "linux || darwin"),
        ("// +build linux", "// +build windows"),
        ("package dispatch", "package other"),
        ('import "time"', 'import . "time"'),
        ('import "time"', 'import "C"'),
        ("retry()", "retry(RetryInterval int)"),
        ("RetryInterval > 0", "RetryInterval >= 0"),
        ("RetryInterval > 0", "RetryInterval > 1"),
        ("RetryInterval > 0", "RetryInterval != 1"),
        ("time.Sleep(RetryInterval)", "time.Sleep(1) // RetryInterval"),
        ("time.Sleep(RetryInterval)", "save(&RetryInterval)"),
        ("time.Sleep(RetryInterval)", "RetryInterval = 1"),
        ('println("Enter a delivery slot")', 'println("Retry") // Enter'),
        ('println("Enter', 'return\n        println("Enter'),
        ('println("Enter', 'panic("Enter'),
        ('println("Enter', 'println(func() int { panic("abort") }(), "Enter'),
        ("if RetryInterval", "RetryInterval := 2\n    if RetryInterval"),
        ("if RetryInterval", "return\n    if RetryInterval"),
        ("if RetryInterval", 'panic("abort")\n    if RetryInterval'),
        ("if RetryInterval", '(panic)("abort")\n    if RetryInterval'),
        ("if RetryInterval", 'func() { panic("abort") }()\n    if RetryInterval'),
    ],
)
def test_require_a_verified_condition_and_an_effect_in_the_other_branch(old: str, new: str) -> None:
    reader = _READER.replace(old, new)
    assert not _local(reader=reader).shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "setting",
    [
        _SETTING.replace("15 *", "0 *"),
        _SETTING.replace("15 * time.Second", "compute()"),
        _SETTING.replace("var RetryInterval", "// var RetryInterval"),
        _SETTING.replace("var RetryInterval", "\nvar RetryInterval"),
        _SETTING.replace("// RetryInterval", "const Old = 9 // RetryInterval"),
        _SETTING.replace('import "time"', 'import time "other"'),
        "//go:build linux\n\n" + _SETTING,
    ],
)
def test_require_an_unconditional_default_and_its_own_documentation(setting: str) -> None:
    assert not _local(setting=setting).shortlist(_QUERY, expected_commit=_REV)


def test_ambiguous_or_changed_catalog_is_not_a_proof() -> None:
    extra = "package dispatch\nfunc update() { RetryInterval = 5 }\n"
    assert not _local(extra=extra).shortlist(_QUERY, expected_commit=_REV)
    assert not _local(old="retry").shortlist(_QUERY, expected_commit=_REV)
    catalog, texts = _catalog(_SETTING, _READER, linked=False)
    narrowed = replace(catalog, path_prefix="src/").with_sources(texts, expected_commit=_REV)
    assert not narrowed or not narrowed.shortlist(_QUERY, expected_commit=_REV)
    missing = replace(catalog, _links_omitted=True).with_sources(texts, expected_commit=_REV)
    assert not missing or not missing.shortlist(_QUERY, expected_commit=_REV)


def test_missing_go_grammar_is_not_a_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog, texts = _catalog(_SETTING, _READER, linked=False)
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    index = catalog.with_sources(texts, expected_commit=_REV)
    assert index and not index.shortlist(_QUERY, expected_commit=_REV)


def test_words_in_the_comment_do_not_establish_an_unrelated_setting() -> None:
    query = _NUMERIC.replace("number of attempts", "maximum price")
    assert not _local(_COUNT, _APPLY).shortlist(query, expected_commit=_REV)


def test_a_single_word_setting_keeps_the_same_evidence_requirements() -> None:
    local = _local(
        _COUNT.replace("AttemptLimit", "Attempts"),
        _APPLY.replace("AttemptLimit", "Attempts"),
    )
    assert local.shortlist(_NUMERIC, expected_commit=_REV) == _PAIR


def test_a_write_beyond_the_indexed_line_budget_prevents_selection() -> None:
    extra = "package dispatch\nfunc update() {\n" + " " * 2100 + "RetryInterval = 3\n}\n"
    assert not _local(extra=extra).shortlist(_QUERY, expected_commit=_REV)


def test_a_write_after_a_go_comment_ending_in_a_slash_prevents_selection() -> None:
    extra = "package dispatch\n/* source path /*/\nfunc init() { RetryInterval = 0 }\n"
    assert not _local(extra=extra).shortlist(_QUERY, expected_commit=_REV)


def test_a_condition_inside_an_unused_callback_is_not_a_read_by_its_owner() -> None:
    reader = _READER.replace("func retry() {", "func retry() {\n    _ = func() {") + "}\n"
    assert not _local(reader=reader).shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "opening",
    [
        "if false {",
        "if ok := false; ok {",
        "if ok := ready(); ok {",
        'if ready() {\n        log()\n        panic("abort")',
    ],
)
def test_a_disabled_or_unverified_branch_does_not_support_a_read(opening: str) -> None:
    reader = _READER.replace("    if RetryInterval", f"    {opening}\n    if RetryInterval") + "}\n"
    assert not _local(reader=reader).shortlist(_QUERY, expected_commit=_REV)


def _guarded(condition: str, declaration: str = "") -> str:
    return (
        _READER.replace("func retry() {", f"{declaration}\nfunc retry() {{\n    if {condition} {{")
        + "}\n"
    )


@pytest.mark.parametrize(
    ("declaration", "condition"),
    [
        ('import "runtime"', 'runtime.GOOS == "windows"'),
        ("const debug = false", "debug"),
        ("var count int", "count != count"),
        ("var count int", "count != count && ready()"),
        ("", "ready() || disabled()"),
        ("", "func() bool { return false }()"),
        ("", "enabled(false)"),
    ],
)
def test_an_unverified_outer_condition_does_not_support_a_setting(
    declaration: str, condition: str
) -> None:
    reader = _guarded(condition, declaration)
    assert not _local(reader=reader).shortlist(_QUERY, expected_commit=_REV)


def test_a_second_outer_predicate_requires_more_evidence() -> None:
    reader = _guarded("ready()").replace(
        "    if RetryInterval", "    if active() {\n    if RetryInterval"
    )
    assert not _local(reader=reader + "}\n").shortlist(_QUERY, expected_commit=_REV)


def test_a_nonempty_package_string_can_guard_a_predicate_call() -> None:
    reader = _guarded('Notice != "" && worker.Ready()', 'import "worker"')
    reader = reader.replace("    if RetryInterval", "    print(Notice)\n    if RetryInterval")
    setting = _SETTING + '\nvar Notice = "Retry details"\n'
    assert _local(setting, reader).shortlist(_QUERY, expected_commit=_REV) == _PAIR
    assert not _local(setting.replace("Retry details", ""), reader).shortlist(
        _QUERY, expected_commit=_REV
    )
    assert not _local(setting, reader.replace("retry()", "retry(Notice string)")).shortlist(
        _QUERY, expected_commit=_REV
    )
    extra = 'package dispatch\nfunc reset() { Notice = "" }\n'
    assert not _local(setting, reader, extra=extra).shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("exit_call", ["os.Exit(1)", "runtime.Goexit()", 'log.Fatal("abort")'])
def test_a_terminating_call_does_not_lead_to_a_setting_read(exit_call: str) -> None:
    package = exit_call.partition(".")[0]
    reader = _READER.replace('import "time"', f'import "time"\nimport "{package}"')
    reader = reader.replace("if RetryInterval", f"{exit_call}\n    if RetryInterval")
    assert not _local(reader=reader).shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize("reader", [_READER, _READER.split("\n\n", 1)[1]])
def test_a_default_documented_for_a_different_target_does_not_match(reader: str) -> None:
    setting = _SETTING.replace("on Linux", "on Windows")
    assert not _local(setting, reader).shortlist(_QUERY, expected_commit=_REV)


def test_negating_a_platform_does_not_select_its_build() -> None:
    query = _QUERY.replace("Our Linux worker", "Our worker outside Linux")
    assert not _local().shortlist(query, expected_commit=_REV)


def test_two_equally_supported_settings_prevent_selection() -> None:
    other = _SETTING[_SETTING.index("// RetryInterval") :].replace("RetryInterval", "RetryTimeout")
    second = (
        _READER[_READER.index("func retry") :]
        .replace("RetryInterval", "RetryTimeout")
        .replace("retry()", "send()")
    )
    local = _local(_SETTING + "\n" + other, _READER + "\n" + second)
    assert not local.shortlist(_QUERY, expected_commit=_REV)
