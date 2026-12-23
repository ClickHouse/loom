"""The checks' results: merged by code in item order, the state they put a registration in,
their stored and answered form, and the login result that says no new login ran."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from server.live.domain import checks
from server.live.domain.checks import CHECK_ITEMS, CheckItem, CheckResult, result

_OK = [result("host", True), result("tls", True), result("login", True)]


def test_merge_replaces_by_code_and_keeps_item_order() -> None:
    golden = result("golden", True, operation="by_day")
    merged = checks.merge([golden, result("tls", False)], _OK)
    assert [r.code for r in merged] == ["host", "tls", "login", "golden"]
    assert merged[1].ok and merged[-1] == golden


@pytest.mark.parametrize(
    ("results", "spec_ready", "state"),
    [
        ([*_OK, result("golden", True)], True, "ready"),
        ([*_OK, result("golden", True)], False, "pending"),
        (_OK, True, "pending"),
        ([*_OK[:2], result("login", False)], True, "refused"),
        ([*_OK, result("golden", False)], True, "refused"),
    ],
)
def test_registration_state(results: list[CheckResult], spec_ready: bool, state: str) -> None:
    assert checks.registration_state(results, spec_ready=spec_ready) == state


def test_only_the_unjudged_login_result_marks_a_run_unjudged() -> None:
    """A run says it judged no login with a result of its own, never by leaving the login
    out: a checklist with no login item judges what it holds."""
    unjudged = result("login", False, detail=checks.LOGIN_UNJUDGED)
    assert checks.judged([*_OK[:2], unjudged]) == (_OK[:2], True)
    assert checks.judged(_OK[:2]) == (_OK[:2], False)
    refused = [*_OK[:2], result("login", False, detail=checks.LOGIN_REFUSED)]
    assert checks.judged(refused) == (refused, False)


def test_stored_items_read_back_as_results() -> None:
    results = [*_OK, result("golden", True, operation="by_day", subject="db.events")]
    stored = json.dumps(checks.items_of(results, login="reader"))
    assert checks.results_of(stored, engine="clickhouse") == results
    assert checks.results_of("", engine="clickhouse") == []


def test_a_stored_result_takes_its_codes_item_number() -> None:
    # A golden check stored as item 11 merges after the profile item, which is 11 now.
    stored = [{"code": "golden", "ok": True, "item": 11}, {"code": "x", "ok": True, "item": 3}]
    [golden, unknown] = checks.results_of(json.dumps(stored), engine="clickhouse")
    assert golden.item == CHECK_ITEMS["golden"].number == 12
    assert unknown.item == 3
    merged = checks.merge([golden], [checks.profile_result("live_work", True)])
    assert [r.code for r in merged] == ["profile", "golden"]


def test_refusal_text_is_one_fixed_sentence_per_failure() -> None:
    failing = [
        result("host", False, detail="db.example.com does not resolve"),
        result("login", False, detail=checks.LOGIN_REFUSED),
    ]
    assert checks.refusal_text(failing) == (
        "The host is refused: db.example.com does not resolve. The target refused the login."
    )
    assert checks.refusal_text(_OK) == ""


def test_items_name_the_title_when_passing_and_the_refusal_when_failing() -> None:
    [ok, failed] = checks.items_of([result("host", True), result("tls", False)])
    assert ok == {
        "item": 1,
        "code": "host",
        "ok": True,
        "sentence": CHECK_ITEMS["host"].title,
        "statement": "",
        "operation": "",
        "subject": "",
    }
    assert failed["item"] == 2 and failed["sentence"] == CHECK_ITEMS["tls"].refusal


def test_the_passing_tls_item_names_the_plain_loopback_connection_it_also_passes() -> None:
    # Fails when the passing sentence claims TLS alone: item 2 passes a plain connection
    # whose every address is loopback, in each engine's checklist.
    [ok] = checks.items_of([result("tls", True)])
    assert ok["sentence"] == "The connection uses TLS, or is a plain one to a loopback address"
    for items in (checks.CHECK_ITEMS, checks.PG_CHECK_ITEMS, checks.PROMQL_CHECK_ITEMS):
        assert items["tls"].title == ok["sentence"]


@pytest.mark.parametrize(
    ("login", "subject", "statement"),
    [
        ("reader", "db.events", "GRANT SELECT ON db.events TO reader"),
        ("we'ird", "db.events", "GRANT SELECT ON db.events TO <login>"),
        ("two words", "not a table", "GRANT SELECT ON <db>.<table> TO <login>"),
    ],
)
def test_a_fix_statement_is_filled_only_with_plain_identifiers(
    monkeypatch: pytest.MonkeyPatch, login: str, subject: str, statement: str
) -> None:
    probe = CheckItem(
        "objects",
        10,
        "Every object is readable",
        "An object is not readable.",
        "GRANT SELECT ON <db>.<table> TO <login>",
    )
    monkeypatch.setitem(CHECK_ITEMS, "objects", probe)  # type: ignore[index]
    [item] = checks.items_of([CheckResult("objects", False, subject=subject, item=10)], login=login)
    assert item["statement"] == statement
    [passing] = checks.items_of([replace(CheckResult("objects", True, item=10))], login=login)
    assert passing["statement"] == ""
