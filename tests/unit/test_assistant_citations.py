"""Citation parsing preserves complete source keys and section names, a knowledge.grep
line verifies a citation of its document alone, and a live citation verifies against the
one call of the answer whose receipt digest it starts."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from server.assistant.app.tools import Receipt
from server.assistant.domain import live_cites
from server.assistant.domain.citations import parse
from tests.unit._assistant_script import citations_of

SQL = "SELECT agent, count() FROM memory GROUP BY agent"
ANSWER = f"""handbook-bot wrote 7 [memory:policy/deploy/freeze@v12], see
[doc:handbook/deploy-runbook.md § Deploy runbook > Canary, revision 3] and
[doc:contracts/hosting.txt] and [code:server/main.py:40], and
[memory:policy/deploy/freeze@v12] again.

```sql
{SQL}
```
"""


def test_every_citation_form_is_parsed_once() -> None:
    cited = parse(ANSWER)
    assert [c.kind for c in cited] == ["memory", "doc", "doc", "code", "sql"]
    memory, runbook, contract, code, sql = cited
    assert memory.key == "policy/deploy/freeze"
    assert runbook.source_uri == "handbook/deploy-runbook.md"
    assert runbook.section == ("Deploy runbook", "Canary")
    assert runbook.revision == "3"
    assert contract.section == () and code.path == "server/main.py"
    assert sql.sql == SQL


def test_a_key_with_an_at_sign_and_a_section_with_a_comma_are_parsed_whole() -> None:
    memory, doc = parse("[memory:user/pref/a@b.com@v3] [doc:spec.pdf § Billing, refunds]")
    assert memory.key == "user/pref/a@b.com"
    assert doc.section == ("Billing, refunds",)


def _grep_receipt(*uris: str) -> Receipt:
    lines = [{"namespace": "team", "source_uri": u, "line": 4, "text": "freeze"} for u in uris]
    result = {"lines": lines, "truncated": False, "scanned_documents": 9}
    return Receipt("knowledge.grep", {"pattern": "freeze"}, result, "model_tool", 1)


def test_a_doc_citation_is_verified_by_a_grep_line_of_its_document() -> None:
    receipts = [_grep_receipt("handbook/deploy-runbook.md", "contracts/hosting.txt")]
    cited = citations_of("[doc:handbook/deploy-runbook.md] [doc:handbook/other.md]", receipts)
    assert [c.verified for c in cited] == [True, False]


def test_a_grep_line_does_not_verify_a_citation_that_names_a_section_or_a_revision() -> None:
    receipts = [_grep_receipt("handbook/deploy-runbook.md")]
    cited = citations_of(
        "[doc:handbook/deploy-runbook.md § Deploy runbook] "
        "[doc:handbook/deploy-runbook.md, revision 3]",
        receipts,
    )
    assert [c.verified for c in cited] == [False, False]


def test_a_live_marker_of_12_to_64_hex_digits_parses_and_a_shorter_one_does_not() -> None:
    (live,) = parse("Seven open [live:0123456789ab], not [live:abc] nor [live:0123456789AB].")
    assert (live.kind, live.digest, live.text) == ("live", "0123456789ab", "[live:0123456789ab]")
    assert [c.digest for c in parse(f"[live:{'a' * 64}]")] == ["a" * 64]


def _live_receipt(*calls: dict[str, Any]) -> Receipt:
    result = live_cites.annotate({"request_id": "r", "calls": list(calls)})
    return Receipt("live.query", {"calls": []}, result, "model_tool", 1)


def _live_call(status: str, digest: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "id": "c1",
        "op": "acme-handbook/tickets/status",
        "source": {"namespace": "acme-handbook", "name": "tickets"},
        "status": status,
        "rows": [{"ticket": "T-1"}],
        "row_count": 1,
        "truncated": status == "partial",
        "as_of": "2026-03-02T09:30:00Z",
        "operation_digest": "9f2c",
        **({"receipt": {"digest": digest}} if digest else {}),
        **extra,
    }


def test_a_live_citation_verifies_against_the_one_call_it_names_and_carries_its_facts() -> None:
    digest = "0123456789ab" + "c" * 52
    (cited,) = citations_of("[live:0123456789ab]", [_live_receipt(_live_call("partial", digest))])
    assert cited.model_dump(include=set(_LIVE_FIELDS)) == {
        "kind": "live",
        "verified": True,
        "reason": "",
        "ref": "acme-handbook/tickets/status",
        "operation": "acme-handbook/tickets/status",
        "namespace": "acme-handbook",
        "parameter_digest": "9f2c",
        "fetched_at": datetime(2026, 3, 2, 9, 30, tzinfo=UTC),
        "row_count": 1,
        "source": "tickets",
        # A partial call answered some rows, not every one.
        "complete": False,
    }
    (whole,) = citations_of("[live:0123456789ab]", [_live_receipt(_live_call("ok", digest))])
    assert whole.complete is True


_LIVE_FIELDS = (
    "kind",
    "verified",
    "reason",
    "ref",
    "operation",
    "namespace",
    "parameter_digest",
    "fetched_at",
    "row_count",
    "source",
    "complete",
)


def test_a_live_citation_no_one_call_answered_is_not_verified_and_says_why() -> None:
    first, second = "0123456789ab" + "c" * 52, "0123456789ab" + "d" * 52
    shared = _live_receipt(_live_call("ok", first), _live_call("ok", second))
    unreceipted = _live_receipt(_live_call("ok", None))
    limited = _live_receipt(_live_call("rate_limited", first))
    for receipts, reason in [
        ([shared], "the live citation is ambiguous"),
        ([unreceipted], "this answer ran no such live operation"),
        ([limited], "this answer ran no such live operation"),
        ([], "this answer ran no such live operation"),
    ]:
        (cited,) = citations_of("[live:0123456789ab]", receipts)
        assert (cited.verified, cited.reason, cited.operation) == (False, reason, "")
    # The full digest tells the two calls apart.
    (full,) = citations_of(f"[live:{second}]", [shared])
    assert full.verified


QUOTE = "Deploys freeze from Friday noon until Monday morning."


def test_a_memory_doc_or_live_citation_may_end_with_a_quote() -> None:
    memory, doc, live = parse(
        f'[memory:user/pref/a@b.com@v3 | "{QUOTE}"] '
        f'[doc:handbook/deploys.md § Deploys > Freeze, revision 4 |"{QUOTE}" ] '
        f'[live:0123456789ab  |  "{QUOTE}"]'
    )
    assert (memory.key, memory.version, memory.quote) == ("user/pref/a@b.com", "3", QUOTE)
    assert (doc.source_uri, doc.section, doc.revision, doc.quote) == (
        "handbook/deploys.md",
        ("Deploys", "Freeze"),
        "4",
        QUOTE,
    )
    assert (live.digest, live.quote) == ("0123456789ab", QUOTE)
    (plain,) = parse("[doc:handbook/deploys.md § Deploys]")
    assert plain.quote == "" and plain.version == ""


def test_a_quote_holding_a_bracket_a_double_quote_or_a_newline_or_past_its_bound_is_no_quote() -> (
    None
):
    for text in (
        '[doc:a.md | "Deploys [freeze] on Fridays at noon"]',
        '[doc:a.md | "Deploys "freeze" on Fridays at noon"]',
        '[doc:a.md | "Deploys freeze on [help:guides/deploys.md"]',
        '[doc:a.md | "Deploys freeze\non Fridays at noon"]',
        '[doc:a.md | "' + "a" * 2001 + '"]',
        '[memory:a@b.org@v1 | "Deploys [freeze] on Fridays at noon"]',
        '[live:0123456789ab | "' + "a" * 2001 + '"]',
    ):
        assert all(c.quote == "" for c in parse(text)), text
    (longest,) = parse('[doc:a.md | "' + "a" * 2000 + '"]')
    assert (longest.source_uri, len(longest.quote)) == ("a.md", 2000)
    (memory,) = parse(f'[memory:a@b.org@v1712345678901234567 | "{QUOTE}"]')
    assert (memory.key, memory.version, memory.quote) == ("a@b.org", "1712345678901234567", QUOTE)


def test_no_document_source_section_or_help_or_code_path_holds_a_square_bracket() -> None:
    # Each stops at the start of the next marker.
    for text in (
        "[doc:a[1.md]",
        "[doc:a.md § Notes [draft]",
        "[help:guides/a[1.md]",
        "[code:src/a[0.py:3]",
    ):
        assert parse(text) == [], text


def test_a_marker_never_spans_lines() -> None:
    for text in (
        f'[doc:a.md\n| "{QUOTE}"]',
        f'[doc:a.md |\n"{QUOTE}"]',
        f'[doc:a.md | "{QUOTE}"\n]',
        "[doc:a.md\n§ Notes]",
        "[doc:a.md § Notes\n, revision 2]",
        f'[memory:a@b.org@v1\n| "{QUOTE}"]',
        "[memory:a@b.org@v1\n]",
        f'[live:0123456789ab | "{QUOTE}"\n]',
        "[help:guides/a.md\n§ Notes]",
        "[help:guides/a.md § Notes\n]",
    ):
        assert parse(text) == [], text
    # Spaces and tabs part a marker's pieces.
    (tabbed,) = parse(f'[doc:a.md\t§\tNotes\t|\t"{QUOTE}"\t]')
    assert (tabbed.source_uri, tabbed.section, tabbed.quote) == ("a.md", ("Notes",), QUOTE)


def test_two_quoted_citations_on_one_line_stay_apart() -> None:
    first, second = parse(f'[doc:a.md | "{QUOTE}"] and [doc:b.md § Notes | "{QUOTE[:30]}"]')
    assert (first.source_uri, first.quote) == ("a.md", QUOTE)
    assert (second.source_uri, second.section, second.quote) == ("b.md", ("Notes",), QUOTE[:30])
    # Two quotes of one source are two citations.
    assert [c.quote for c in parse(f'[doc:a.md | "{QUOTE}"] [doc:a.md | "{QUOTE[:30]}"]')] == [
        QUOTE,
        QUOTE[:30],
    ]


def test_a_long_unterminated_marker_is_rejected_quickly() -> None:
    for text in (
        "[doc:" + "a" * 100_000,
        "[memory:" + "x@" * 50_000,
        "[live:" + "a" * 100_000,
        # A run of unclosed markers, as long as an answer's text may be, and longer.
        "[doc:" * 4_000,
        "[doc:" * 20_000,
        "[doc:a § " * 11_000,
        "[help:" * 3_400,
        "[help:" * 20_000,
        "[help:a § " * 2_000,
        "[code:" * 20_000,
        "[code:a:1" * 2_200,
        # Runs of blanks, which part a marker's pieces.
        "[doc:a" + " " * 100_000,
        "[doc:a § b" + " " * 100_000,
        "[doc:a, revision 2 |" + " " * 100_000,
        "[memory:a@v1 |" + " " * 100_000,
        "[help:a § b" + "\t" * 100_000,
        "[live:0123456789ab" + " " * 100_000,
    ):
        started = time.perf_counter()
        assert parse(text) == []
        assert time.perf_counter() - started < 0.5, text[:12]
