"""`rerank_outcome`: one call to a reranker, its order or why it kept the input order. A
configured endpoint takes the request shape its options name, its own timeout and its
bearer token; each call and each skip is counted by endpoint, never by URL."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from server.core.errors import EgressRefused, ModelEndpointInsecure
from server.memory.app import rerank
from server.settings import settings
from tests.fixtures.fake_rerank_endpoint import FakeRerankEndpoint, serve

TOKEN = "tok-canary-0123456789"


def _candidates(*texts: str) -> list[rerank.RerankCandidate]:
    return [rerank.RerankCandidate(f"k{i}", "n", t, "document", 0.5) for i, t in enumerate(texts)]


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool, str | None]]:
    """Each rerank the metrics count: (endpoint, a call was made, the skip's reason)."""
    seen: list[tuple[str, bool, str | None]] = []

    def record(endpoint: str, *, called: bool, skipped: str | None, ms: int) -> None:
        seen.append((endpoint, called, skipped))

    monkeypatch.setattr(rerank.metrics, "record_rerank", record)
    return seen


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRerankEndpoint]:
    """The common-shape fake as endpoint `fixture`, with its token and a 0.25 s timeout."""
    with serve() as endpoint:
        monkeypatch.setattr(settings, "rerank_endpoints_json", f'{{"fixture": "{endpoint.url}"}}')
        monkeypatch.setattr(
            settings,
            "rerank_endpoint_options_json",
            '{"fixture": {"shape": "common", "timeout_s": 0.25}}',
        )
        monkeypatch.setattr(
            settings, "rerank_endpoint_tokens_json", f'{{"{endpoint.url}": "{TOKEN}"}}'
        )
        yield endpoint


async def _outcome(
    candidates: list[rerank.RerankCandidate], endpoint: str = "fixture"
) -> rerank.RerankOutcome:
    return await rerank.rerank_outcome(
        endpoint=endpoint,
        prompt_template="",
        query="lamp wicks",
        candidates=candidates,
        timeout_s=rerank.endpoint_timeout_s(endpoint, 8.0),
        org="o",
    )


async def test_the_common_shape_sends_the_shortest_first_and_maps_each_index_back(
    fake: FakeRerankEndpoint, counted: list[Any]
) -> None:
    """Fails when the body is not the common shape, the documents are not sorted by length
    (a model server pads each batch to its longest), or an index is read as a place in the
    input instead of in the documents sent."""
    candidates = _candidates("a long passage on lamps", "short", "a mid passage")
    out = await _outcome(candidates)
    assert fake.bodies == [
        {
            "query": "lamp wicks",
            "documents": ["short", "a mid passage", "a long passage on lamps"],
            "top_n": 3,
        }
    ]
    # The fake answers the documents reversed: the longest first.
    assert (out.state, out.reason) == ("applied", None)
    assert [(c.memory_key, c.rank_score) for c in out.ordered] == [
        ("k0", 1.0),
        ("k2", 0.6667),
        ("k1", 0.3333),
    ]
    assert [id(c) for c in out.ordered] == [id(candidates[i]) for i in (0, 2, 1)]
    assert out.ms >= 0 and counted == [("fixture", True, None)]


@pytest.mark.parametrize(
    ("results", "order"),
    [
        # Out of range, negative, not an int, or named again: dropped.
        (
            [{"index": 2}, {"index": 9}, {"index": -1}, {"index": "0"}, {"index": 2}],
            ["k2", "k0", "k1"],
        ),
        # A candidate the reply leaves out follows in input order, unscored.
        ([{"index": 1, "relevance_score": 0.5}], ["k1", "k0", "k2"]),
    ],
)
def test_an_index_the_batch_lacks_or_names_twice_is_dropped(
    results: list[Any], order: list[str]
) -> None:
    batch = _candidates("a", "b", "c")
    ordered = rerank._indexed_order({"results": results}, batch, batch)
    assert ordered is not None and [c.memory_key for c in ordered] == order


@pytest.mark.parametrize(
    ("shape", "payload"),
    [
        ("common", {}),
        ("common", {"results": "x"}),
        ("common", []),
        ("common", "busy"),
        ("common", {"ranked": []}),
        # A list that names no candidate the batch holds.
        ("common", {"results": []}),
        ("common", {"results": [{"index": 9}, {"index": -1}]}),
        ("loom", {"ranked": []}),
        ("loom", {"ranked": [{"memory_key": "elsewhere", "namespace": "n"}]}),
    ],
    ids=repr,
)
async def test_a_reply_without_a_results_list_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeRerankEndpoint,
    counted: list[Any],
    shape: str,
    payload: Any,
) -> None:
    """Fails when a reply that orders no candidate counts as an applied rerank: the fused
    order would be labelled as the endpoint's, and its failure hidden from the skip
    alert."""

    async def answer(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(
        settings, "rerank_endpoint_options_json", f'{{"fixture": {{"shape": "{shape}"}}}}'
    )
    monkeypatch.setattr(rerank, "_post", answer)
    candidates = _candidates("a", "b")
    out = await _outcome(candidates)
    assert out.ordered is candidates and (out.state, out.reason) == ("skipped", "error")
    assert counted == [("fixture", True, "error")]


async def test_a_broken_endpoint_is_an_error_whose_log_line_holds_no_url(
    fake: FakeRerankEndpoint, counted: list[Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a failed call is not an error, or its log line holds the endpoint's URL
    (an answer's error text names the request's URL) instead of its name and status."""
    fake.mode = "broken"
    candidates = _candidates("a", "b")
    with caplog.at_level(logging.WARNING, logger=rerank.log.name):
        out = await _outcome(candidates)
    assert out.ordered is candidates and (out.state, out.reason) == ("skipped", "error")
    assert counted == [("fixture", True, "error")]
    assert [r.getMessage() for r in caplog.records if r.name == rerank.log.name] == [
        "rerank.call to fixture failed (HTTPStatusError 500); falling back to input order"
    ]
    assert fake.url.split("/rerank")[0] not in caplog.text


@pytest.mark.parametrize(
    "refusal",
    [ModelEndpointInsecure("plain-HTTP endpoint"), EgressRefused("host not listed")],
    ids=["posture", "outbound"],
)
async def test_a_call_refused_before_it_was_sent_is_unavailable_and_no_call(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeRerankEndpoint,
    counted: list[Any],
    refusal: Exception,
) -> None:
    """Fails when a call held before any byte went out counts as a call the endpoint
    timed out or failed: it would raise the endpoint's skip share and its alert, or mark
    the reranker failing in provider health."""
    from server.observability import degradations, provider_health

    async def refused(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        raise refusal

    monkeypatch.setattr(rerank, "_post", refused)
    provider_health.reset()
    candidates = _candidates("a", "b")
    try:
        with degradations.scoped() as noted:
            out = await _outcome(candidates)
        failing = provider_health.status()["providers"]
    finally:
        provider_health.reset()
    assert out.ordered is candidates and (out.state, out.reason, out.ms) == (
        "skipped",
        "unavailable",
        0,
    )
    assert not out.called and counted == [("fixture", False, "unavailable")]
    assert [str(n).split(" (")[0] for n in noted] == ["rerank: input_order_kept"]
    assert failing == {}


async def test_an_endpoint_past_its_own_timeout_is_skipped_as_timed_out(
    fake: FakeRerankEndpoint, counted: list[Any]
) -> None:
    """Fails when an endpoint's `timeout_s` does not bound its call, or the cut call is not
    named a timeout."""
    fake.mode, fake.slow_s = "slow", 5.0
    candidates = _candidates("a", "b")
    began = time.monotonic()
    out = await _outcome(candidates)
    assert time.monotonic() - began < 4.0  # cut at 0.25 s, never at the answer
    assert out.ordered is candidates and (out.state, out.reason) == ("skipped", "timeout")
    assert counted == [("fixture", True, "timeout")]


def test_an_endpoint_without_options_waits_the_calling_ops_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a URL map entry with no options entry loses the op's rerank timeout: an
    upgraded configuration keeps reranking under the default."""
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"plain": "https://r.example/v1"}')
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", "{}")
    assert rerank.endpoint_timeout_s("plain", settings.knowledge_search_rerank_timeout_s) == 8.0
    assert rerank.endpoint_timeout_s("plain", None) is None
    assert rerank.configured_endpoint("plain") == rerank.RerankEndpoint(
        "plain", "https://r.example/v1", "loom", None
    )


async def test_one_candidate_or_an_unknown_name_makes_no_call(
    fake: FakeRerankEndpoint, counted: list[Any]
) -> None:
    one = _candidates("a")
    out = await _outcome(one)
    assert out.ordered is one and (out.state, out.reason, out.ms) == ("skipped", "too_few", 0)
    two = _candidates("a", "b")
    out = await _outcome(two, endpoint="unknown")
    assert out.ordered is two and (out.state, out.reason) == ("skipped", "not_configured")
    assert fake.bodies == []
    assert counted == [("fixture", False, "too_few"), ("other", False, "not_configured")]


async def test_an_order_that_agrees_with_the_input_is_applied(
    monkeypatch: pytest.MonkeyPatch, fake: FakeRerankEndpoint
) -> None:
    async def agreed(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        payload = {"results": [{"index": 0, "relevance_score": 0.9}, {"index": 1}]}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(rerank, "_post", agreed)
    candidates = _candidates("a", "b")
    out = await _outcome(candidates)
    assert out.state == "applied" and out.ordered == candidates
    assert out.ordered is not candidates


async def test_the_token_rides_as_bearer_and_reaches_no_log(
    fake: FakeRerankEndpoint, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when an endpoint's token is not sent as its bearer token, is sent to an
    endpoint it does not name, or reaches a log record on a failure."""
    with caplog.at_level(logging.DEBUG):
        await _outcome(_candidates("a", "b"))
        fake.mode = "broken"
        await _outcome(_candidates("a", "b"))
    assert fake.authorizations == [f"Bearer {TOKEN}"] * 2
    assert TOKEN not in caplog.text
    assert not [r for r in caplog.records if TOKEN in str(r.args)]
    assert settings.rerank_endpoint_token("https://rerank.example/v1") == ""


async def test_a_name_moved_live_to_another_url_sends_that_host_no_token(
    monkeypatch: pytest.MonkeyPatch, fake: FakeRerankEndpoint
) -> None:
    """Fails when a token follows an endpoint's name: a live change of the URL map could
    then point the name at any host and send it a secret read only at startup."""
    with serve() as elsewhere:
        monkeypatch.setattr(settings, "rerank_endpoints_json", f'{{"fixture": "{elsewhere.url}"}}')
        out = await _outcome(_candidates("a", "b"))
    assert out.state == "applied" and elsewhere.authorizations == [""]
    assert fake.authorizations == []


async def test_the_loom_shape_reads_a_ranked_list_by_key(
    monkeypatch: pytest.MonkeyPatch, fake: FakeRerankEndpoint
) -> None:
    """Fails when an endpoint with no shape option stops taking Loom's own body, or when
    the length sort reorders the reply's keys."""
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", "{}")
    sent: list[dict[str, Any]] = []

    async def ranked(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        sent.append(body)
        payload = {"ranked": [{"memory_key": "k0", "namespace": "n", "rank_score": 0.7}]}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(rerank, "_post", ranked)
    out = await _outcome(_candidates("a long one", "b"))
    assert [c["memory_key"] for c in sent[0]["candidates"]] == ["k1", "k0"]
    assert [(c.memory_key, c.rank_score) for c in out.ordered] == [("k0", 0.7), ("k1", None)]


def test_a_metric_names_a_builtin_by_its_kind_and_never_a_url(
    fake: FakeRerankEndpoint,
) -> None:
    assert rerank.metric_endpoint("builtin:cohere:rerank-v3") == "builtin:cohere"
    assert rerank.metric_endpoint("builtin:local:jina-v1-turbo") == "builtin:local"
    assert rerank.metric_endpoint("builtin:openai") == "builtin:openai"
    assert rerank.metric_endpoint("fixture") == "fixture"
    # A name no endpoint holds, and a URL, are one series.
    assert rerank.metric_endpoint("unknown") == "other"
    assert rerank.metric_endpoint("https://rerank.example/v1") == "other"


def test_the_alerts_share_is_the_setting_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the gauge the skip alert compares with holds the started-with share, so
    a live change of knowledge_search_rerank_skip_incident_share would not move the
    alert."""
    from server.observability import metrics_gauges

    kept: dict[str, Any] = {}

    class _Meter:
        def create_observable_gauge(self, name: str, callbacks: list[Any], **_: Any) -> None:
            kept[name] = callbacks[0]

    metrics_gauges._register_rerank_gauges(_Meter())
    monkeypatch.setattr(settings, "knowledge_search_rerank_skip_incident_share", 0.35)
    (observed,) = kept["loom.rerank.skip_incident_share"](None)
    assert observed.value == 0.35


def test_an_endpoint_added_live_starts_its_series_at_zero_when_adopted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an endpoint added by a live override starts its call and skip series
    only at its first call: the zero and the first count then land in one export, and the
    alert's `increase()` drops that call."""
    from server.core import settings_overrides as so
    from server.observability import metrics

    added: list[tuple[str, int, dict[str, str]]] = []

    class _Instrument:
        def __init__(self, name: str) -> None:
            self.name = name

        def add(self, value: int, attributes: dict[str, str]) -> None:
            added.append((self.name, value, attributes))

    class _Meter:
        def create_counter(self, name: str, **_: Any) -> _Instrument:
            return _Instrument(name)

        def create_histogram(self, name: str, **_: Any) -> _Instrument:
            return _Instrument(name)

    for name in ("_rerank_calls", "_rerank_skips", "_rerank_duration"):
        monkeypatch.setattr(metrics, name, None)
    monkeypatch.setattr(metrics, "_rerank_started", set())
    # The overrides' state as at import, and no hook but the one registered here.
    for name, value in (
        ("_applied", {}),
        ("_started_with", {}),
        ("_derived", set()),
        ("_adopt_hooks", []),
    ):
        monkeypatch.setattr(so, name, value)
    monkeypatch.setattr(so, "_adopted", so._adopted)
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"boot": "https://rerank.example/a"}')
    metrics._init_rerank_instruments(_Meter())
    assert {a["endpoint"] for _, _, a in added} == {"boot"}
    added.clear()
    urls = '{"boot": "https://rerank.example/a", "live": "https://rerank.example/b"}'
    so.adopt({so.KIND: {("rerank_endpoints_json",): urls}})
    assert ("loom.rerank.calls", 0, {"endpoint": "live"}) in added
    assert {a["endpoint"] for _, _, a in added} == {"live"}
    assert {a.get("reason") for n, _, a in added if n == "loom.rerank.skips"} == {
        "timeout",
        "error",
    }


async def test_rerank_returns_the_order_alone(
    fake: FakeRerankEndpoint,
) -> None:
    """`rerank` hands back the input list itself on a skip, which code.search reads."""
    candidates = _candidates("a", "b")
    assert (
        await rerank.rerank(
            endpoint="unknown", prompt_template="", query="q", candidates=candidates, org="o"
        )
        is candidates
    )
    ordered = await asyncio.wait_for(
        rerank.rerank(
            endpoint="fixture", prompt_template="", query="q", candidates=candidates, org="o"
        ),
        5,
    )
    assert [c.memory_key for c in ordered] == ["k1", "k0"]
