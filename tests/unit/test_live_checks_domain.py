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


@pytest.mark.parametrize(
    ("address", "off_loopback"),
    [
        ("127.0.0.1", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("203.0.113.10", True),
        ("2001:db8::1", True),
        ("::ffff:203.0.113.10", True),
    ],
)
def test_a_plain_connection_is_judged_by_the_ipv4_address_an_ipv6_one_carries(
    address: str, off_loopback: bool
) -> None:
    """An IPv4 address carried in an IPv6 one is judged as the IPv4 address. Python
    releases answer `is_loopback` differently for the carrier of a loopback one, so on a
    release that answers False the case fails for a rule that reads the carrier."""
    assert checks.plain_off_loopback(False, address) is off_loopback
    assert checks.plain_off_loopback(True, address) is False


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


def test_a_mapped_registration_numbers_its_own_items() -> None:
    found = [
        result("worker_configured", True, engine="mapped"),
        result("profile_approved", False, engine="mapped", detail="aaaaaaaaaaaa"),
        result("golden", True, engine="mapped"),
    ]
    assert [r.item for r in found] == [1, 2, 4]
    stored = json.dumps(checks.items_of(found))
    back = checks.results_of(stored, engine="mapped")
    assert [(r.code, r.ok, r.item) for r in back] == [(r.code, r.ok, r.item) for r in found]
    assert checks.refusal_text(found[1:2]) == (
        "Live profile aaaaaaaaaaaa is not approved for this organization in the worker routes file."
    )
    # The golden code is each engine's own item, in its own words and with its own fix.
    failed = result(
        "golden",
        False,
        engine="mapped",
        detail="no_account",
        operation="my_tickets",
        fix=checks.MAPPED_GOLDEN_FIXES["no_account"],
    )
    [item] = checks.items_of([failed])
    assert (item["item"], item["sentence"], item["statement"]) == (
        4,
        "Operation my_tickets failed its golden call (no_account).",
        "Approve from your own sign-in session, with an active account on the account profile.",
    )
    assert checks.items_of(back)[-1]["sentence"] == (
        "Every operation's golden call answers its declared columns"
    )
    assert checks.items_of([result("golden", True)])[0]["sentence"] == (CHECK_ITEMS["golden"].title)
    merged = checks.merge_items(
        stored, [result("account_profile_approved", True, engine="mapped")], engine="mapped"
    )
    assert [(d["item"], d["code"]) for d in merged] == [
        (1, "worker_configured"),
        (2, "profile_approved"),
        (3, "account_profile_approved"),
        (4, "golden"),
    ]
