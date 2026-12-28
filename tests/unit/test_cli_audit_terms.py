"""`loom audit term` (the Python SDK's command): the sentences over the shared fixture,
what it sends, what it prints and its exit codes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_audit_terms

from tests.unit.test_cli_curator import _wired

ROWS = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "ontology_audit_rows.json").read_text()
)["rows"]


@pytest.mark.parametrize("row", ROWS, ids=[r["case"] for r in ROWS])
def test_each_fixture_row_reads_as_its_sentence(row: dict[str, Any]) -> None:
    assert cli_audit_terms.sentence(row["event_type"], row["subject"], "acme") == row["sentence"]


def test_a_row_of_another_event_has_no_sentence() -> None:
    assert cli_audit_terms.sentence("memory.set", {"kind": "entity_type", "name": "x"}) is None


# ---------------------------------------------------------------- the command


class _Wire:
    """A server that answers each op from a queue of (status, body) and keeps what it got."""

    def __init__(self, *replies: tuple[int, Any]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path.removeprefix("/v1/"), json.loads(request.content)))
        status, body = self.replies.pop(0)
        return httpx.Response(status, json=body)


def _page(rows: list[dict[str, Any]], **more: Any) -> tuple[int, dict[str, Any]]:
    """An `audit.list` answer: each subject as JSON text, as the wire serves it."""
    wire = [{**r, "subject": json.dumps(r["subject"])} for r in rows]
    return 200, {"rows": wire, "next_cursor": None, **more}


def _listed(*entries: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return 200, {"namespace": "billing", "entries": list(entries)}


def _entry(name: str, kind: str = "entity_type", **more: Any) -> dict[str, Any]:
    return {"kind": kind, "name": name, "status": "accepted", **more}


def _case(case: str) -> dict[str, Any]:
    return next(r for r in ROWS if r["case"] == case)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def wire(*replies: tuple[int, Any]) -> _Wire:
        return _wired(monkeypatch, tmp_path, _Wire(*replies))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["audit", "term", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_kind_and_name_read_the_terms_rows_newest_first(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_case("a description edit"), _case("a retire")]
    wire = wired(_listed(_entry("customer")), _page(rows))
    code, out, err = _run(capsys, "entity_type/customer", "--namespace", "billing")
    # The stored spelling as written: no "using" line.
    assert (code, err) == (0, "")
    # The actor as a person reads it: `human:bo@acme.com` is bo@acme.com.
    assert out.splitlines() == [
        "AT                    ACTOR        EVENT                        SUMMARY",
        "2026-12-19 10:00 UTC  bo@acme.com  namespace.register_ontology  Changed customer (entity type)",
        "2026-12-17 10:00 UTC  bo@acme.com  namespace.register_ontology  Retired customer (entity type)",
    ]
    [(_, listed), (op, body)] = wire.calls
    assert (listed["kind"], listed["names"]) == ("entity_type", ["customer"])
    assert op == "audit.list"
    assert (body["namespace"], body["term_kind"], body["term_name"]) == (
        "billing",
        "entity_type",
        "customer",
    )
    # The whole history: no period bound.
    assert "since" not in body and body["limit"] == 100


@pytest.mark.parametrize(
    ("term", "kind", "name"),
    [
        (["entity_type/SalesOrder"], "entity_type", "SalesOrder"),
        (["entity_type/Sales Order"], "entity_type", "Sales Order"),
        # Split at the first `/` only: an entity type's name may hold one.
        (["entity_type/Sales/Order"], "entity_type", "Sales/Order"),
        (["relation_verb/fixes"], "relation_verb", "fixes"),
        (["Sales/Order", "--kind", "entity_type"], "entity_type", "Sales/Order"),
    ],
)
def test_a_kind_and_a_name_no_term_has_are_sent_as_written(
    wired: Any, capsys: pytest.CaptureFixture[str], term: list[str], kind: str, name: str
) -> None:
    """A name with a kind needs no term to be read: its history may outlive the
    namespace's entry."""
    wire = wired(_listed(), _page([_case("a name with a slash")]))
    code, out, _ = _run(capsys, *term, "--namespace", "billing")
    assert code == 0 and "using" not in out
    listed, body = wire.calls[0][1], wire.calls[1][1]
    assert (listed["kind"], listed["names"]) == (kind, [name])
    assert (body["term_kind"], body["term_name"]) == (kind, name)


@pytest.mark.parametrize(
    "term", [["entity_type/Customers"], ["Customers", "--kind", "entity_type"]]
)
def test_a_kind_and_a_folded_name_take_the_stored_name(
    wired: Any, capsys: pytest.CaptureFixture[str], term: list[str]
) -> None:
    """Fails when either spelling of the argument sends the name as typed: the filter
    matches the stored name exactly, and `Customers` would find no row of `customer`."""
    wire = wired(_listed(_entry("customer")), _page([_case("a confirmation")]))
    code, out, _ = _run(capsys, *term, "--namespace", "billing")
    assert code == 0
    assert out.splitlines()[0] == "Customers: using entity type customer (accepted)."
    assert "Confirmed customer (entity type) still holds" in out
    assert [op for op, _ in wire.calls] == ["namespace.list_ontology", "audit.list"]
    assert (wire.calls[0][1]["kind"], wire.calls[0][1]["names"]) == ("entity_type", ["Customers"])
    body = wire.calls[1][1]
    assert (body["term_kind"], body["term_name"]) == ("entity_type", "customer")


def test_a_bare_name_takes_its_kind_and_stored_name(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a folded spelling is sent as typed: the filter matches the stored name
    exactly, and `Customers` would find no row."""
    wire = wired(_listed(_entry("customer")), _page([_case("a new entity type")]))
    code, out, _ = _run(capsys, "Customers", "--namespace", "billing")
    assert code == 0
    assert out.splitlines()[0] == "Customers: using entity type customer (accepted)."
    assert [op for op, _ in wire.calls] == ["namespace.list_ontology", "audit.list"]
    assert wire.calls[0][1]["names"] == ["Customers"]
    body = wire.calls[1][1]
    assert (body["term_kind"], body["term_name"]) == ("entity_type", "customer")


def test_a_bare_name_no_term_has_exits_2(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wire = wired(_listed())
    code, out, err = _run(capsys, "custmer", "--namespace", "billing")
    assert (code, out) == (2, "")
    assert err.strip() == (
        "loom audit term: no term custmer in billing; write KIND/NAME, such as entity_type/customer"
    )
    assert [op for op, _ in wire.calls] == ["namespace.list_ontology"]


@pytest.mark.parametrize("term", ["entity_type/", "  "])
def test_an_empty_name_exits_2(wired: Any, capsys: pytest.CaptureFixture[str], term: str) -> None:
    wire = wired()
    code, _, err = _run(capsys, term, "--namespace", "billing")
    assert code == 2 and "write KIND/NAME" in err
    assert not wire.calls


@pytest.mark.parametrize(
    "term", [["entity_type/Customers"], ["Customers", "--kind", "entity_type"]]
)
def test_org_scope_reads_every_namespace(
    wired: Any, capsys: pytest.CaptureFixture[str], term: list[str]
) -> None:
    """No namespace holds the terms to resolve the name against: either spelling is sent
    as written, and no terms are read."""
    rows = [{**_case("a retire"), "namespace": "payments"}, _case("a new entity type")]
    wire = wired(_page(rows))
    code, out, _ = _run(capsys, *term, "--scope", "org", "--org", "acme")
    assert code == 0
    header, *lines = out.splitlines()
    assert header.split() == ["AT", "NAMESPACE", "ACTOR", "EVENT", "SUMMARY"]
    assert [line.split()[3] for line in lines] == ["payments", "billing"]
    [(op, body)] = wire.calls
    assert op == "audit.list" and body["namespace"] is None
    assert (body["term_kind"], body["term_name"]) == ("entity_type", "Customers")


def test_org_scope_takes_no_bare_name(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    """With no kind and no terms to read, the kind of a NAME is unknown."""
    wire = wired()
    code, _, err = _run(capsys, "customer", "--scope", "org", "--org", "acme")
    assert code == 2
    assert err.strip() == (
        "loom audit term: with --scope org, write KIND/NAME, such as entity_type/customer"
    )
    assert not wire.calls


def test_org_scope_and_a_namespace_are_one_or_the_other(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["audit", "term", "entity_type/x", "--scope", "org", "--namespace", "billing"])
    assert e.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_no_row_says_when_the_term_was_updated_and_exits_1(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entry the name reached says who saved it last; no read follows the empty page,
    so none can fail after the answer is known."""
    updated = (datetime.now(UTC) - timedelta(days=2, hours=1)).isoformat()
    wire = wired(
        _listed(_entry("Customer"), _entry("customer", updated_at=updated, created_by="ann")),
        _page([]),
    )
    code, out, err = _run(capsys, "entity_type/customer", "--namespace", "billing")
    assert (code, out.strip()) == (1, "No audit events for customer; updated 2 d ago by ann")
    assert err.strip() == "also matches: Customer (accepted)"
    assert [op for op, _ in wire.calls] == ["namespace.list_ontology", "audit.list"]
    body = wire.calls[0][1]
    assert (body["kind"], body["names"], body["status"]) == ("entity_type", ["customer"], None)


def test_a_refused_terms_read_reads_no_history(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the name is matched as written after the terms could not be read: a
    folded spelling would find no row and print a false "No audit events"."""
    refused = (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "Needs a viewer."}})
    wire = wired(refused)
    code, out, err = _run(capsys, "entity_type/Customers", "--namespace", "billing")
    assert (code, out) == (2, "")
    assert err.strip() == "loom audit term: Needs a viewer. (AUTH_INSUFFICIENT)"
    assert [op for op, _ in wire.calls] == ["namespace.list_ontology"]


@pytest.mark.parametrize(
    "entries",
    [
        # A seed relation no one stored has no writer to name.
        [_entry("fixes", kind="relation_verb", created_by="")],
        [],
    ],
)
def test_no_row_and_no_writer_says_no_more(
    wired: Any, capsys: pytest.CaptureFixture[str], entries: list[dict[str, Any]]
) -> None:
    wired(_listed(*entries), _page([]))
    code, out, _ = _run(capsys, "relation_verb/fixes", "--namespace", "billing")
    assert (code, out.strip()) == (1, "No audit events for fixes")


def test_no_row_on_an_org_wide_read_reads_no_terms(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired(_page([]))
    code, out, _ = _run(capsys, "entity_type/customer", "--scope", "org", "--org", "acme")
    assert (code, out.strip()) == (1, "No audit events for customer")
    assert [op for op, _ in wire.calls] == ["audit.list"]


def test_limit_reads_pages_up_to_it(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    row = _case("a description edit")
    first = (200, {**_page([row, row])[1], "next_cursor": "c1"})
    wire = wired(_listed(_entry("customer")), first, _page([row, row]))
    code, out, _ = _run(capsys, "entity_type/customer", "--namespace", "billing", "--limit", "3")
    assert code == 0 and len(out.splitlines()) == 1 + 3
    pages = [body for op, body in wire.calls if op == "audit.list"]
    assert [body["limit"] for body in pages] == [3, 1]
    assert pages[1]["cursor"] == "c1"


def test_the_pages_notes_follow_the_rows(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when the command drops what a page says it could not read: the history
    would read as whole."""
    first = (200, {**_page([_case("a retire")])[1], "next_cursor": "c1"})
    wired(_listed(_entry("customer")), first, _page([], degraded=["rows_unread"]))
    code, out, err = _run(capsys, "entity_type/customer", "--namespace", "billing")
    assert code == 0 and "Retired customer (entity type)" in out
    assert err.strip() == "degraded: rows_unread"


def test_json_prints_the_rows(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired(_listed(_entry("customer")), _page([_case("a retire")]))
    code, out, _ = _run(capsys, "entity_type/customer", "--namespace", "billing", "--json")
    assert code == 0
    [row] = json.loads(out)
    assert row["event_type"] == "namespace.register_ontology"


def test_a_server_that_ignores_the_term_exits_2(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server a release behind answers every row, unfiltered: printing them would call
    another term's rows this one's history. The SDK raises `NotAppliedError` on such a
    page (`APPLIED_FIELDS`), and the command prints why."""
    wired(
        _listed(_entry("customer")),
        _page([_case("a retire")], ignored_args=["term_kind", "term_name"]),
    )
    code, out, err = _run(capsys, "entity_type/customer", "--namespace", "billing")
    assert (code, out) == (2, "")
    assert err.strip() == cli_audit_terms.NOT_YET


def test_a_refused_read_exits_2(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    refused = (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "Needs a viewer."}})
    wired(_listed(_entry("customer")), refused)
    code, out, err = _run(capsys, "entity_type/customer", "--namespace", "billing")
    assert (code, out) == (2, "")
    assert err.strip() == "loom audit term: Needs a viewer. (AUTH_INSUFFICIENT)"
