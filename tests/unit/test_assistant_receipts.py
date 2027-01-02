"""A query result a chart may plot is a receipt named by the digest its op returned: an
`insights.query` result's `sql_digest`, each usable `live.query` call's own
`receipt.digest`, and for a `knowledge.query` result, which returns none, the host's
digest of what it read. A reference names a receipt by its whole digest or a unique
prefix of at least 12 hex digits, compared bare; a shape the rules do not cover gives
no receipt."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from server.assistant.app.charts import Charting, ChartLimits, declare
from server.assistant.domain.receipts import QueryReceipt, bare, find_receipt, query_receipts
from server.live.domain.receipts import result_digest
from tests.unit._assistant_script import composite_call, composite_part, composite_receipt

HEX = hashlib.sha256(b"SELECT day, count() FROM tickets GROUP BY day").hexdigest()
SQL_DIGEST = f"sha256:{HEX}/48"


def _insights(**changes: Any) -> dict[str, Any]:
    return {
        "columns": [
            {"name": "tickets", "type": "UInt64"},
            {"name": "day", "type": "Date"},
            {"name": "region", "type": "Nullable(String)"},
        ],
        "rows": [[12, "2026-01-01", "eu"], [7, "2026-01-02", None]],
        "row_count": 2,
        "truncated": False,
        "sql_digest": SQL_DIGEST,
        **changes,
    }


def _knowledge(**changes: Any) -> dict[str, Any]:
    return {
        "columns": [{"name": "team", "type": "string"}, {"name": "open", "type": "number"}],
        "rows": [["core", 4], ["edge", 2]],
        "truncated": False,
        "complete": True,
        "receipt": {
            "snapshots": [],
            "plan": {},
            "sql": "SELECT team, count() FROM t WHERE state = {p0:String} GROUP BY team",
            "params": {"p0": "open", "p1": "x"},
        },
        **changes,
    }


COLUMNS = [("ticket", "String"), ("state", "String"), ("age_days", "UInt32")]


def _call(call_id: str, values: list[list[Any]], *, status: str = "ok", **changes: Any) -> dict:
    """A live call's answer in objects format, its receipt digest the live plane's over
    exactly the rows `values` holds."""
    names = [name for name, _ in COLUMNS]
    digest = result_digest(f"acme/tickets/{call_id}", "p" * 64, COLUMNS, values)
    return {
        "id": call_id,
        "op": f"acme/tickets/{call_id}",
        "status": status,
        "columns": [list(c) for c in COLUMNS],
        "rows": [dict(zip(names, row, strict=True)) for row in values],
        "row_count": len(values),
        "truncated": False,
        "operation_digest": f"op-{call_id}",
        "receipt": {"digest": digest, "op": f"acme/tickets/{call_id}", "rows": len(values)},
        **changes,
    }


def test_an_insights_query_result_is_one_receipt_named_by_its_sql_digest() -> None:
    (receipt,) = query_receipts("insights.query", {"sql": "SELECT 1"}, _insights())
    assert receipt.columns == ("tickets", "day", "region")
    assert receipt.rows == ((12, "2026-01-01", "eu"), (7, "2026-01-02", None))
    assert receipt.kinds == ("number", "temporal", "text")
    assert receipt.digest == SQL_DIGEST
    assert (receipt.rows_cut, receipt.read_cut) == (False, False)


@pytest.mark.parametrize(
    ("type_name", "kind"),
    [
        ("LowCardinality(Nullable(String))", "text"),
        ("Nullable(DateTime64(3, 'UTC'))", "temporal"),
        ("Decimal(18, 4)", "number"),
        ("Float64", "number"),
        ("Enum8('a' = 1)", "text"),
        ("UUID", "text"),
        ("IPv4", "text"),
        ("Bool", "other"),
        ("Array(String)", "other"),
    ],
)
def test_a_clickhouse_type_reads_as_its_kind(type_name: str, kind: str) -> None:
    result = {"columns": [{"name": "c", "type": type_name}], "rows": [], "sql_digest": SQL_DIGEST}
    (receipt,) = query_receipts("insights.query", {}, result)
    assert receipt.kinds == (kind,)


def test_an_insights_query_result_without_a_digest_is_no_receipt() -> None:
    assert query_receipts("insights.query", {}, _insights(sql_digest="")) == ()


@pytest.mark.parametrize(
    ("changes", "rows_cut", "read_cut"),
    [
        ({"truncated": True}, True, False),
        ({"cut": {"reason": "budget", "dropped": 3}}, True, False),
        ({"doc_sets": [{"name": "late", "truncated": True}]}, False, True),
        ({"doc_sets": [{"name": "late", "truncated": False}]}, False, False),
    ],
)
def test_a_cut_insights_result_says_so(
    changes: dict[str, Any], rows_cut: bool, read_cut: bool
) -> None:
    (receipt,) = query_receipts("insights.query", {}, _insights(**changes))
    assert (receipt.rows_cut, receipt.read_cut) == (rows_cut, read_cut)


@pytest.mark.parametrize(
    ("cut", "lower_bound", "misassigned"),
    [
        ((), False, False),
        (("all",), True, False),
        (("red",), False, True),
        (("all", "blue"), False, True),
    ],
)
def test_a_cut_set_a_categorisation_tests_makes_no_count_a_lower_bound(
    cut: tuple[str, ...], lower_bound: bool, misassigned: bool
) -> None:
    # A categorisation of docs_all that tests docs_blue and docs_red: a document a tested
    # set lost is counted under a later label, whose count can then be too high.
    sets = [
        {"name": name, "truncated": name in cut, "tested": name != "all"}
        for name in ("all", "blue", "red")
    ]
    (receipt,) = query_receipts("insights.query", {}, _insights(doc_sets=sets))
    assert (receipt.read_cut and not receipt.misassigned) is lower_bound
    assert receipt.misassigned is misassigned


def _chart(found: tuple[QueryReceipt, ...], x: str, y: str) -> dict[str, Any]:
    """What the model reads back for a bar of `y` by `x` over the one receipt in `found`."""
    charting = Charting(ChartLimits(per_answer=2, max_points=100, max_series=5))
    charting.add(found)
    (receipt,) = found
    raw = {"receipt": bare(receipt.digest), "mark": "bar", "x": x, "y": y, "title": "T"}
    return declare(raw, charting)


_LOWER = {"chart": {"title": "T (lower bound)", "points": 2, "lower_bound": True}}


def _refused(answered: dict[str, Any]) -> Any:
    """The reason a declaration was refused for, else what it answered."""
    return answered["error"]["reason"] if "error" in answered else answered


@pytest.mark.parametrize("cut", ["all", "a"])
def test_over_a_cut_set_only_a_count_is_a_lower_bound(cut: str) -> None:
    # A set keeps the documents it reached first: an average, a sum, a minimum or a
    # maximum over them can sit on either side of the whole set's, and only a count can
    # only grow with the documents the cut left out.
    result = _insights(
        columns=[
            {"name": "day", "type": "Date"},
            {"name": "tickets", "type": "UInt64", "counts": True},
            {"name": "mean_age", "type": "Float64"},
        ],
        rows=[["2026-01-01", 12, 3.5], ["2026-01-02", 7, 1.25]],
        doc_sets=[{"name": name, "truncated": name == cut} for name in ("a", "all")],
    )
    found = query_receipts("insights.query", {}, result)
    assert _chart(found, "day", "tickets") == _LOWER
    assert _refused(_chart(found, "day", "mean_age")) == "partial_values"


def test_over_an_incomplete_dataset_only_a_count_is_a_lower_bound() -> None:
    plan = {
        "aggregates": [
            {"fn": "count", "column": None, "name": "open"},
            {"fn": "count_distinct", "column": {"dataset": "t", "name": "owner"}, "name": "owners"},
            {"fn": "avg", "column": {"dataset": "t", "name": "age"}, "name": "age"},
        ]
    }
    result = _knowledge(
        columns=[
            {"name": "team", "type": "string"},
            {"name": "open", "type": "number"},
            {"name": "owners", "type": "number"},
            {"name": "age", "type": "number"},
        ],
        rows=[["core", 4, 2, 2.5], ["edge", 2, 1, 1.0]],
        complete=False,
        receipt={**_knowledge()["receipt"], "plan": plan},
    )
    found = query_receipts("knowledge.query", {"datasets": [{"alias": "t"}]}, result)
    assert _chart(found, "team", "open") == _LOWER
    assert _chart(found, "team", "owners") == _LOWER
    assert _refused(_chart(found, "team", "age")) == "partial_values"


def test_a_partial_composite_query_part_bounds_only_the_counts_of_its_plan() -> None:
    # A composite's query part runs a `knowledge.query` plan and takes its counts from it:
    # over an incomplete dataset its count is a lower bound and its average is no bound.
    plan = {
        "aggregates": [
            {"fn": "count", "column": None, "name": "changes"},
            {"fn": "avg", "column": {"dataset": "t", "name": "age"}, "name": "age"},
        ]
    }
    result = _knowledge(
        columns=[
            {"name": "branch", "type": "string"},
            {"name": "changes", "type": "number"},
            {"name": "age", "type": "number"},
        ],
        rows=[["main", 14, 3.5], ["release", 2, 1.0]],
        complete=False,
        receipt={**_knowledge()["receipt"], "plan": plan},
    )
    call = composite_call()
    call["parts"] = [composite_part("branches", "query", "partial", result)]
    found = query_receipts("live.query", {}, composite_receipt(call).result)
    assert [r.counts for r in found] == [(False, True, False)]
    assert _chart(found, "branch", "changes") == _LOWER
    assert _refused(_chart(found, "branch", "age")) == "partial_values"


def test_a_knowledge_query_result_is_one_receipt_with_the_host_digest() -> None:
    arguments = {"datasets": [{"alias": "t"}], "limit": 100}
    (receipt,) = query_receipts("knowledge.query", arguments, _knowledge())
    assert receipt.columns == ("team", "open") and receipt.kinds == ("text", "number")
    assert len(receipt.digest) == 64 and int(receipt.digest, 16) >= 0
    again = query_receipts("knowledge.query", dict(arguments), _knowledge())
    assert again[0].digest == receipt.digest
    changed = _knowledge(rows=[["core", 4], ["edge", 3]])
    assert query_receipts("knowledge.query", arguments, changed)[0].digest != receipt.digest
    incomplete = query_receipts("knowledge.query", arguments, _knowledge(complete=False))
    truncated = query_receipts("knowledge.query", arguments, _knowledge(truncated=True))
    assert (incomplete[0].read_cut, incomplete[0].rows_cut) == (True, False)
    assert (truncated[0].read_cut, truncated[0].rows_cut) == (False, True)


@pytest.mark.parametrize(
    ("resume", "rows_cut"),
    [
        ({"reply_offset": 40, "reply_set": "s" * 64}, True),
        ({"reply_offset": 40, "reply_item_offset": 12, "reply_set": "s" * 64}, True),
        ({"reply_offset": 0}, False),
    ],
)
def test_a_later_page_of_a_cut_knowledge_reply_says_its_rows_were_cut(
    resume: dict[str, Any], rows_cut: bool
) -> None:
    """A page that continues a cut reply holds only the rows earlier pages left out, and
    the last page names no cut; a `reply_offset` of 0 names no position, so its page is
    a first one."""
    arguments = {"datasets": [{"alias": "t"}], "limit": 600, **resume}
    (receipt,) = query_receipts("knowledge.query", arguments, _knowledge())
    assert receipt.rows_cut is rows_cut


def test_a_knowledge_digest_covers_the_statement_and_not_the_order_of_its_params() -> None:
    plain = _knowledge()
    reordered = _knowledge()
    reordered["receipt"] = {**plain["receipt"], "params": {"p1": "x", "p0": "open"}}
    rebound = _knowledge()
    rebound["receipt"] = {**plain["receipt"], "params": {"p0": "closed", "p1": "x"}}
    (a,) = query_receipts("knowledge.query", {}, plain)
    (b,) = query_receipts("knowledge.query", {}, reordered)
    (c,) = query_receipts("knowledge.query", {}, rebound)
    assert a.digest == b.digest != c.digest


def test_each_usable_live_call_is_a_receipt_named_by_its_own_digest() -> None:
    first = _call("c1", [["T-1", "open", 3], ["T-2", "closed", 9]])
    cut = _call("c2", [["T-3", "open", 1]], status="cut_off")
    refused = {"id": "c3", "op": "acme/tickets/c3", "status": "refused", "reason": "denied"}
    skipped = {"id": "c4", "op": "acme/tickets/c4", "status": "skipped"}
    csv = _call("c5", [["T-4", "open", 2]], rows="ticket,state,age_days\nT-4,open,2\n")
    result = {"request_id": "r", "calls": [first, cut, refused, skipped, csv]}
    receipts = query_receipts("live.query", {}, result)
    assert [r.digest for r in receipts] == [first["receipt"]["digest"], cut["receipt"]["digest"]]
    assert [r.rows_cut for r in receipts] == [False, True]
    assert receipts[0].rows == (("T-1", "open", 3), ("T-2", "closed", 9))
    assert receipts[0].kinds == ("text", "text", "number")


@pytest.mark.parametrize("receipt", [None, {}, {"digest": ""}, {"digest": "not hex"}])
def test_a_live_call_without_a_receipt_digest_is_no_receipt(receipt: Any) -> None:
    call = _call("c1", [["T-1", "open", 3]])
    call["receipt"] = receipt
    assert query_receipts("live.query", {}, {"calls": [call]}) == ()


HANDLE = {"id": "h1", "expires_at": "2026-03-02T10:00:00Z", "bytes": 10}


@pytest.mark.parametrize(
    ("changes", "rows_cut", "read_cut"),
    [
        # A reduction names the handle of the input it grouped: every group is here.
        ({"handle": HANDLE}, False, False),
        ({"handle": HANDLE, "truncated": True, "cut": {"reason": "budget"}}, True, False),
        ({"truncated": True}, True, False),
        ({"cut": {"reason": "budget"}}, True, False),
        ({"status": "partial"}, False, True),
    ],
)
def test_a_cut_or_partial_live_call_says_so(
    changes: dict[str, Any], rows_cut: bool, read_cut: bool
) -> None:
    call = _call("c1", [["T-1", "open", 3]], **changes)
    (receipt,) = query_receipts("live.query", {}, {"calls": [call]})
    assert (receipt.rows_cut, receipt.read_cut) == (rows_cut, read_cut)


def test_a_partial_live_call_bounds_no_column() -> None:
    # A live call's columns say nothing of what they measure, so one that answered in part
    # bounds none of them: a column not known to be a count is never a lower bound.
    call = _call("c1", [["T-1", "open", 3], ["T-2", "open", 9]], status="partial")
    found = query_receipts("live.query", {}, {"calls": [call]})
    assert _refused(_chart(found, "ticket", "age_days")) == "partial_values"
    (receipt,) = found
    assert receipt.counts == (False, False, False)


def test_an_objects_row_missing_a_column_reads_it_as_null() -> None:
    call = _call("c1", [["T-1", "open", 3]])
    call["rows"] = [{"ticket": "T-1", "state": "open"}]
    (receipt,) = query_receipts("live.query", {}, {"calls": [call]})
    assert receipt.rows == (("T-1", "open", None),)


def test_a_table_s_constants_go_back_at_their_places() -> None:
    rows = [["T-1", "open", 3], ["T-2", "open", 9]]
    call = _call("c1", rows, rows=[["T-1", 3], ["T-2", 9]], constants={"state": "open"})
    (receipt,) = query_receipts("live.query", {}, {"calls": [call]})
    assert receipt.columns == ("ticket", "state", "age_days")
    assert [list(r) for r in receipt.rows] == rows
    # The rows rebuilt are those the live plane's digest covers.
    assert result_digest("acme/tickets/c1", "p" * 64, COLUMNS, receipt.rows) == receipt.digest


def test_a_live_column_of_dates_reads_as_temporal() -> None:
    call = _call("c1", [["T-1", "open", 3]])
    call["columns"] = [["day", "Date"], ["n", "UInt32"]]
    call["rows"] = [{"day": "2026-01-01", "n": 1}, {"day": "2026-01-02T08:00:00Z", "n": None}]
    (receipt,) = query_receipts("live.query", {}, {"calls": [call]})
    assert receipt.kinds == ("temporal", "number")


@pytest.mark.parametrize(
    ("op", "result"),
    [
        ("insights.query", _insights(rows=[{"tickets": 1}])),
        ("insights.query", _insights(rows=[[12, "2026-01-01"]])),
        ("insights.query", _insights(columns="tickets")),
        ("knowledge.query", _knowledge(receipt=None)),
        ("live.query", {"calls": {"c1": {}}}),
        ("live.query", {"calls": [_call("c1", [["T-1", "open", 3]], rows=[["T-1", "open"]])]}),
        ("memory.search", {"results": []}),
    ],
)
def test_a_malformed_result_is_no_receipt(op: str, result: dict[str, Any]) -> None:
    assert query_receipts(op, {}, result) == ()
    assert query_receipts(op, {}, "not a result") == ()  # type: ignore[arg-type]


def test_bare_lowercases_and_drops_the_prefix_and_the_length() -> None:
    assert bare(f"  SHA256:{HEX.upper()}/48 ") == HEX
    assert bare(HEX) == HEX


def test_a_reference_names_one_receipt_by_its_digest_or_a_unique_prefix() -> None:
    (sql,) = query_receipts("insights.query", {}, _insights())
    live_call = _call("c1", [["T-1", "open", 3]])
    (live,) = query_receipts("live.query", {}, {"calls": [live_call]})
    held = _held(sql, live)
    for ref in (SQL_DIGEST, HEX, HEX[:12], HEX[:12].upper()):
        assert find_receipt(held, ref) is sql, ref
    assert find_receipt(held, live.digest) is live
    assert find_receipt(held, live.digest[:16]) is live
    assert find_receipt(held, HEX[:11]) is None
    assert find_receipt(_held(sql), hashlib.sha256(b"another").hexdigest()) is None
    twin = query_receipts("insights.query", {}, _insights(sql_digest=HEX[:12] + "0" * 52))[0]
    assert find_receipt(_held(sql, twin), HEX[:12]) is None


def _held(*found: QueryReceipt) -> dict[str, QueryReceipt]:
    """`found` keyed by bare digest, as an answer's charting holds them."""
    return {bare(r.digest): r for r in found}


def test_the_same_statement_received_twice_keeps_the_later_rows() -> None:
    charting = Charting(ChartLimits(per_answer=2, max_points=100, max_series=5))
    charting.add(query_receipts("insights.query", {}, _insights()))
    later = _insights(rows=[[30, "2026-01-01", "eu"]])
    charting.add(query_receipts("insights.query", {}, later))
    assert len(charting.receipts) == 1
    resolved = find_receipt(charting.receipts, HEX[:12])
    assert resolved is not None and resolved.rows == ((30, "2026-01-01", "eu"),)
