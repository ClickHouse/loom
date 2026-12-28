"""A PromQL live source's enforced matchers go into every selector of a query and nowhere
else: a function's strings, a label list after `by` or `on`, a modifier and a number keep
their text, and a query Loom cannot read is refused rather than sent as written: a
keyword an API would read as a metric name, a selector block or a label list holding
anything but its items, a range that is no duration, and a query too long once the
matchers are added. The query's ranges are read in the same pass."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.live.api.models_sources import Matcher
from server.live.domain import promql
from server.live.domain.promql import MatcherLike, PromqlTooLong, PromqlUnreadable, tokens

TENANT = (Matcher(label="tenant", value="a"),)


def inject(query: str, matchers: Sequence[MatcherLike], **kw: Any) -> str:
    """The text `promql.inject` gives `query`, which a request sends."""
    return promql.inject(query, matchers, **kw).text


@pytest.mark.parametrize(
    ("query", "sent"),
    [
        ("up", 'up{tenant="a"}'),
        ('up{job="x"}', 'up{job="x",tenant="a"}'),
        ('up{job="x",}', 'up{job="x",tenant="a"}'),
        ("x{}", 'x{tenant="a"}'),
        ('{__name__="up"}', '{__name__="up",tenant="a"}'),
        (
            "sum by (job) (rate(http_requests_total[5m]))",
            'sum by (job) (rate(http_requests_total{tenant="a"}[5m]))',
        ),
        ("sum(up) by (job)", 'sum(up{tenant="a"}) by (job)'),
        ("sum without (instance) (up)", 'sum without (instance) (up{tenant="a"})'),
        (
            "rate(a[5m]) / ignoring(code) group_left rate(b[5m])",
            'rate(a{tenant="a"}[5m]) / ignoring(code) group_left rate(b{tenant="a"}[5m])',
        ),
        ("a and on(job) b", 'a{tenant="a"} and on(job) b{tenant="a"}'),
        (
            "a * on(x) group_left(y) b",
            'a{tenant="a"} * on(x) group_left(y) b{tenant="a"}',
        ),
        ("a or b", 'a{tenant="a"} or b{tenant="a"}'),
        ("sum by () (up)", 'sum by () (up{tenant="a"})'),
        ("sum by (job,) (up)", 'sum by (job,) (up{tenant="a"})'),
        ('{"my.metric", job="x"}', '{"my.metric", job="x",tenant="a"}'),
        ('{"my.metric"}', '{"my.metric",tenant="a"}'),
        ("sum", 'sum{tenant="a"}'),
        ('count_values("v", up)', 'count_values("v", up{tenant="a"})'),
        (
            'label_replace(up, "dst", "$1", "src", "(.*)")',
            'label_replace(up{tenant="a"}, "dst", "$1", "src", "(.*)")',
        ),
        ("topk(5, up)", 'topk(5, up{tenant="a"})'),
        ("up offset 5m", 'up{tenant="a"} offset 5m'),
        ("up @ start()", 'up{tenant="a"} @ start()'),
        ("max_over_time(up[1h:5m] offset 1d)", 'max_over_time(up{tenant="a"}[1h:5m] offset 1d)'),
        ("up > bool 1", 'up{tenant="a"} > bool 1'),
        ("up # a comment naming x\n", 'up{tenant="a"} # a comment naming x\n'),
        # A carriage return ends a comment, as it does for the query API.
        ("vector(1) # x\r+ up", 'vector(1) # x\r+ up{tenant="a"}'),
        ("vector(1)", "vector(1)"),
        ("NaN", "NaN"),
        ("Inf", "Inf"),
    ],
)
def test_each_selector_gets_the_matchers_and_nothing_else_changes(query: str, sent: str) -> None:
    assert inject(query, TENANT) == sent


@pytest.mark.parametrize(
    "query",
    [
        "up{",
        "up\\",
        "up)",
        "x[5m",
        'a{b{c="d"}}',
        'x[up{a="b"}]',
        # An `or` between a block's matchers would read the series of every tenant.
        'up{job="x" or env="y"}',
        'up{job="x", env}',
        "up{job=x}",
        'up{a:b="x"}',
        "{,}",
        "sum by (a b) (up)",
        "sum by (rate(x)) (up)",
        # Keywords an API reads as metric names where an expression starts.
        "by",
        "sum(rate(by[5m]))",
        "x or or",
        "x + offset",
        "(without)",
        'by{job="x"}',
        "on(job) x",
        # Digits of other scripts and superscripts, which PromQL does not read as numbers.
        "\u0663",
        "up > \u00b2",
        "up > .\u0663",
    ],
)
def test_a_query_it_cannot_read_is_refused(query: str) -> None:
    with pytest.raises(PromqlUnreadable):
        inject(query, TENANT)


def test_a_query_too_long_with_the_matchers_is_refused() -> None:
    query = "+".join(["a"] * 1_000)
    assert len(inject(query, TENANT, max_chars=20_000)) == len(query) + 1_000 * 12
    with pytest.raises(PromqlTooLong):
        inject(query, TENANT, max_chars=10_000)


def test_many_selectors_take_their_matchers_in_one_pass() -> None:
    query = "+".join(["a"] * 30_000)
    sent = inject(query, TENANT, max_chars=1_000_000)
    assert sent.count('a{tenant="a"}') == 30_000 and len(sent) == len(query) + 30_000 * 12


def test_no_matchers_leaves_the_text_byte_for_byte() -> None:
    query = 'sum by (job) (rate(up{job="x" ,}[5m]))  # kept\n'
    assert inject(query, ()) == query


def test_a_matcher_value_is_escaped_as_a_promql_string() -> None:
    m = Matcher(label="env", value='prod "x"\n\\')
    assert inject("up", (m,)) == 'up{env="prod \\"x\\"\\n\\\\"}'


def test_several_matchers_join_in_order() -> None:
    ms = (Matcher(label="tenant", value="a"), Matcher(label="env", op="!=", value="dev"))
    assert inject("up", ms) == 'up{tenant="a",env!="dev"}'


def test_a_string_holding_braces_is_one_token() -> None:
    query = 'label_replace(up, "dst", "{x}", "src", "[a]")'
    kinds = [t.kind for t in tokens(query)]
    assert kinds.count("string") == 4
    assert inject(query, TENANT).count("{") == 2


def test_ranges_and_subquery_resolutions_are_read_in_seconds() -> None:
    query = "rate(x[5m]) + max_over_time(y[1h30m:15s]) + z[2d:]"
    assert promql.inject(query, ()).ranges == (
        (300.0, None),
        (5400.0, 15.0),
        (172800.0, None),
    )


def test_a_range_after_a_comment_that_a_carriage_return_ends_is_read() -> None:
    query = "vector(1) # x\r+ rate(up[30d])"
    assert promql.inject(query, TENANT).ranges == ((2_592_000.0, None),)


@pytest.mark.parametrize("query", ["rate(up[5m+1m])", "rate(up[later])", "x[5m:1m:1m]"])
def test_a_range_it_cannot_read_is_refused_with_the_matchers_or_without(query: str) -> None:
    for matchers in (TENANT, ()):
        with pytest.raises(PromqlUnreadable):
            promql.inject(query, matchers)


def test_the_text_and_its_ranges_come_from_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []

    def recorded(text: str) -> list[promql.Token]:
        read.append(text)
        return tokens(text)

    monkeypatch.setattr(promql, "tokens", recorded)
    found = promql.inject("rate(up[5m]) # x\r+ y", TENANT)
    assert found.text == 'rate(up{tenant="a"}[5m]) # x\r+ y{tenant="a"}'
    assert found.ranges == ((300.0, None),) and len(read) == 1
