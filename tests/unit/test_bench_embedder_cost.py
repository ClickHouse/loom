"""The self-hosted content embedder's cost check (`bench/embedder_cost.py`): a million
tokens priced from a GPU hour and the tokens a second it embeds, the verdict at each of its
lines, the batch calls and then the queries sent through the content embedder's own client,
a failed or cancelled phase ending every call it sent, and the command's refusals. Until the
check and the answer-quality comparison pass, content's default embedder is the
provider's."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from collections.abc import Awaitable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from bench import content_scale_gates as gates
from bench import embedder_cost as ec
from server.clients import _http
from server.core.errors import ProviderUnavailableError
from server.embedding import compatible
from server.embedding import content as content_embedding
from server.embedding._provider import MalformedEmbedding, count_tokens
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.prefix import PrefixEmbedder
from server.settings import Settings, settings
from tests.unit.clock_fake import ManualClock

MODEL = "open-weights/embed-1024@0123abcd"
ROOT = "http://content-embedder.test:8080/v1"
CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "loom" / "values.yaml"
DOCS = [
    {"_id": f"d{i}", "title": f"Title {i}", "text": f"Passage {i} about topic {i % 3}. " * 4}
    for i in range(7)
]
QUERIES = [{"_id": f"q{i}", "text": f"what is topic {i}"} for i in range(3)]


@pytest.fixture
def self_hosted(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(settings, "content_embedding_provider", "compatible")
    monkeypatch.setattr(settings, "content_embedding_base_url", ROOT)
    monkeypatch.setattr(settings, "content_embedding_model", MODEL)
    monkeypatch.setattr(settings, "content_embedding_max_input_tokens", 512)
    monkeypatch.setattr(settings, "embedding_retry_total_s", 1.0)
    monkeypatch.setenv("LOOM_CONTENT_EMBEDDING_API_KEY", "content-test-key")
    return monkeypatch


class Endpoint:
    """An OpenAI-compatible endpoint that records each request's inputs, the batch calls in
    flight, and those in flight when each query arrives, and answers as the model it was
    sent with a usage count of one token an input. A batch call takes `batch_s`, so calls
    sent together overlap, and the first query `first_query_s`."""

    def __init__(self, status: int = 200, batch_s: float = 0.01, first_query_s: float = 0) -> None:
        self.status = status
        self.batch_s = batch_s
        self.first_query_s = first_query_s
        self.batches: list[list[str]] = []
        self.queries: list[str] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self.in_flight_at_queries: list[int] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        texts = body["input"]
        if self.status != 200:
            return httpx.Response(self.status)
        if len(texts) == 1 and texts[0].startswith("what is"):
            self.queries.append(texts[0])
            self.in_flight_at_queries.append(self.in_flight)
            if len(self.queries) == 1:
                await asyncio.sleep(self.first_query_s)
        else:
            self.batches.append(texts)
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
            await asyncio.sleep(self.batch_s)
            self.in_flight -= 1
        data = [{"index": i, "embedding": [1.0] + [0.0] * 1023} for i in range(len(texts))]
        usage = {"total_tokens": len(texts)}
        return httpx.Response(200, json={"model": body["model"], "data": data, "usage": usage})


class Failing:
    """An OpenAI-compatible endpoint that answers a request with `bad` in its input at once
    with no vector, a malformed answer that is never retried, and any other after `slow_s`
    when its first text starts with `slow`. It records each text sent and counts the
    requests in flight, a request cancelled on its way included."""

    def __init__(self, slow: str = "", slow_s: float = 0.5) -> None:
        self.slow = slow
        self.slow_s = slow_s
        self.texts: list[str] = []
        self.in_flight = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        texts = body["input"]
        self.texts.extend(texts)
        self.in_flight += 1
        try:
            if any("bad" in text for text in texts):
                return httpx.Response(200, json={"model": body["model"], "data": []})
            if texts[0].startswith(self.slow):
                await asyncio.sleep(self.slow_s)
            data = [{"index": i, "embedding": [1.0] + [0.0] * 1023} for i in range(len(texts))]
            return httpx.Response(200, json={"model": body["model"], "data": data})
        finally:
            self.in_flight -= 1


def _serve(monkeypatch: pytest.MonkeyPatch, endpoint: Endpoint | Failing) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))
    monkeypatch.setattr(compatible, "get_model_client", lambda: client)
    return client


def _dataset(
    root: Path,
    docs: Sequence[dict[str, str]] = DOCS,
    queries: Sequence[dict[str, str]] = QUERIES,
) -> Path:
    (root / "qrels").mkdir(parents=True)
    (root / "corpus.jsonl").write_text("".join(json.dumps(d) + "\n" for d in docs))
    (root / "queries.jsonl").write_text("".join(json.dumps(q) + "\n" for q in queries))
    rows = "".join(f"q{i}\td{i}\t1\n" for i in range(3))
    (root / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\n" + rows)
    return root


# -- the arithmetic and the verdict ------------------------------------------------------------


def test_a_million_tokens_cost_the_gpu_hour_over_the_tokens_it_embeds_in_an_hour() -> None:
    # $4 an hour at 400,000 tokens a second is $0.0028 a million; the provider's small
    # model's $0.02 is reached at 55,556 tokens a second.
    assert ec.dollars_a_million(400_000, 4.0) == pytest.approx(4 / 1440)
    assert ec.dollars_a_million(55_556, 4.0) == pytest.approx(0.02, rel=1e-4)
    assert ec.dollars_a_million(800_000, 4.0) == pytest.approx(ec.dollars_a_million(400_000, 2.0))


@pytest.mark.parametrize(
    ("dollars", "p99", "outcome"),
    [
        (0.0028, 30.0, "pass"),
        (0.001, 5.0, "pass"),
        (0.00281, 30.0, "reprice"),
        (0.02, 30.0, "reprice"),
        (0.0201, 5.0, "provider"),
        (0.0201, 31.0, "provider"),
        (0.001, 30.01, "slow"),
        (0.01, 31.0, "slow"),
    ],
)
def test_the_verdict_at_each_line(dollars: float, p99: float, outcome: str) -> None:
    assert ec.verdict(dollars, p99, line=0.0028, provider=0.02) == outcome


@pytest.mark.parametrize(
    ("dollars", "p99", "ingest_bound", "query_bound", "outcome"),
    [
        # A bound phase's rate is a floor and its p99 a ceiling: within both lines, it passes.
        (0.001, 5.0, True, True, "pass"),
        # A miss on a bound phase's figure is no verdict.
        (0.01, 5.0, True, False, "harness"),
        (0.0201, 5.0, True, False, "harness"),
        (0.001, 31.0, False, True, "harness"),
        # A miss on the other phase's figure stands, whatever the bound phase's figure...
        (0.0201, 5.0, False, True, "provider"),
        (0.0201, 31.0, False, True, "provider"),
        (0.001, 31.0, True, False, "slow"),
        (0.01, 31.0, True, False, "slow"),
        (0.0201, 31.0, True, False, "slow"),
        # ...apart from the line's: it reprices the line only beside a p99 that passed.
        (0.01, 5.0, False, True, "reprice"),
        (0.01, 31.0, False, True, "harness"),
    ],
)
def test_a_phase_bound_by_the_harness_can_pass_the_run_but_not_fail_it(
    dollars: float, p99: float, ingest_bound: bool, query_bound: bool, outcome: str
) -> None:
    found = ec.verdict(
        dollars,
        p99,
        line=0.0028,
        provider=0.02,
        ingest_bound=ingest_bound,
        query_bound=query_bound,
    )
    assert found == outcome


@pytest.mark.parametrize(
    ("dollars", "p99", "outcome"),
    [
        # Queries sent short of the asked rate came from a loop that fell behind: their p99
        # decides nothing...
        (0.001, 5.0, "harness"),
        (0.001, 31.0, "harness"),
        # ...so the line's miss reprices nothing, and only the provider's stands.
        (0.01, 5.0, "harness"),
        (0.01, 31.0, "harness"),
        (0.0201, 31.0, "provider"),
    ],
)
def test_queries_sent_short_of_the_rate_neither_pass_nor_fail_the_p99(
    dollars: float, p99: float, outcome: str
) -> None:
    assert ec.verdict(dollars, p99, line=0.0028, provider=0.02, short=True) == outcome


async def test_a_phase_records_the_share_of_its_time_on_this_process_cpu() -> None:
    async def busy() -> str:
        end = time.perf_counter() + 0.05
        while time.perf_counter() < end:
            pass
        return "busy"

    result, seconds, share = await ec.phase(busy())
    assert result == "busy" and seconds >= 0.05 and share > 0.5
    _, seconds, share = await ec.phase(asyncio.sleep(0.05))
    assert seconds >= 0.05 and share < 0.5


def test_the_percentile_is_the_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert ec.percentile(values, 0.5) == 50.0
    assert ec.percentile(values, 0.99) == 99.0
    assert ec.percentile(values[:10], 0.99) == 10.0  # under 100 values: the largest
    assert ec.percentile([7.0], 0.5) == 7.0


def test_the_records_take_their_fields_by_name() -> None:
    # Nothing type-checks bench/, so a positional call, where two adjacent fields of one
    # type could swap unseen, fails when it runs.
    with pytest.raises(TypeError):
        ec.Load(1, 1, 1, 10.0)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        ec.Run(0.1, 1, 1, 1, [1.0], 10.0, 0.1, 0.1)  # type: ignore[call-arg]


def test_content_embeds_with_the_provider_by_default_in_code_and_chart() -> None:
    defaults = Settings(_env_file=None)
    assert (defaults.content_embedding_provider, defaults.content_embedding_base_url) == ("", "")
    assert defaults.content_model().startswith("prefix:1024:")
    assert yaml.safe_load(CHART.read_text())["contentEmbedder"]["enabled"] is False


# -- the two phases ----------------------------------------------------------------------------


async def test_each_window_goes_once_in_batch_calls_then_queries_with_none_in_flight(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    inputs = [f"window {i} " + "word " * i for i in range(10)]
    queries = ["what is one", "what is two"]
    endpoint = Endpoint(first_query_s=0.5)
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=3, batch=4, queries=3, queries_a_second=1000.0)
        run = await ec.measure(embedder, inputs, queries, load)
    assert sorted(t for batch in endpoint.batches for t in batch) == sorted(inputs)
    assert sorted(len(batch) for batch in endpoint.batches) == [2, 4, 4]
    assert endpoint.most_in_flight == 3  # --concurrency calls at once
    assert endpoint.queries == ["what is one", "what is two", "what is one"]
    assert endpoint.in_flight_at_queries == [0, 0, 0]
    assert run.inputs == run.answered == 10 and len(run.query_ms) == 3
    # Tokens and the endpoint's count are the batch calls' alone, which the price reads.
    assert run.tokens == sum(count_tokens(t) for t in inputs)
    assert run.endpoint_tokens == 10
    # The price's seconds are the batch calls' alone: the slow first query is not in them.
    assert 0.01 <= run.seconds < 0.5
    assert max(run.query_ms) >= 500
    assert run.ingest_cpu_share >= 0 and run.query_cpu_share >= 0


async def test_queries_go_out_at_the_asked_rate(self_hosted: pytest.MonkeyPatch) -> None:
    # Each send is due at a time counted from the start: a gap counted from the last send
    # would add each wakeup's lateness, a millisecond or more, to every later query.
    queries, rate = 200, 400.0
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    yield_to_loop = asyncio.sleep

    async def late_wakeup(delay: float) -> None:
        if delay > 0:
            clock.advance(delay + 0.001)
        await yield_to_loop(0)

    endpoint = Endpoint()
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=1, batch=1, queries=queries, queries_a_second=rate)
        with self_hosted.context() as timing:
            timing.setattr(loop, "time", clock.monotonic)
            timing.setattr(asyncio, "sleep", late_wakeup)
            start = loop.time()
            query_ms, offered = await ec.ask(embedder, ["what is it"], load)
            seconds = loop.time() - start
    assert endpoint.queries == ["what is it"] * queries
    assert len(query_ms) == queries
    assert seconds == pytest.approx(queries / rate, rel=0.05)
    assert offered == pytest.approx(rate, rel=0.05)


async def test_an_endpoint_that_is_down_fails_the_run(self_hosted: pytest.MonkeyPatch) -> None:
    async with _serve(self_hosted, Endpoint(status=503)):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=1, batch=1, queries=1, queries_a_second=10.0)
        with pytest.raises(ProviderUnavailableError):
            await ec.measure(embedder, ["a window"], ["what is it"], load)


async def test_a_failed_query_ends_every_other_query_before_ask_raises(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    endpoint = Failing()
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=1, batch=1, queries=3, queries_a_second=1000.0)
        # The failing query's own error, not a group of every query's.
        with pytest.raises(MalformedEmbedding):
            await ec.ask(embedder, ["what is a", "what is bad", "what is c"], load)
        assert endpoint.in_flight == 0
        sent = list(endpoint.texts)
        await asyncio.sleep(0.6)  # past the slow answer
        assert endpoint.texts == sent


async def test_a_failed_batch_call_ends_every_other_caller_before_ingest_raises(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    endpoint = Failing()
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=4, batch=1, queries=1, queries_a_second=10.0)
        with pytest.raises(MalformedEmbedding):
            await ec.ingest(embedder, ["w a", "w bad", "w c", "w d"], load)
        assert endpoint.in_flight == 0


async def test_a_cancelled_ask_ends_the_queries_it_sent(self_hosted: pytest.MonkeyPatch) -> None:
    endpoint = Failing()  # every query answers after 0.5 s
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=1, batch=1, queries=50, queries_a_second=20.0)
        task = asyncio.create_task(ec.ask(embedder, ["what is a"], load))
        await asyncio.sleep(0.3)  # cancelled while it still sends
        assert endpoint.in_flight > 0
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert endpoint.in_flight == 0


async def test_a_cancelled_ingest_ends_its_batch_calls(self_hosted: pytest.MonkeyPatch) -> None:
    endpoint = Failing()  # every batch call answers after 0.5 s
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        load = ec.Load(concurrency=4, batch=1, queries=1, queries_a_second=10.0)
        task = asyncio.create_task(ec.ingest(embedder, [f"w {i}" for i in range(8)], load))
        await asyncio.sleep(0.1)
        assert endpoint.in_flight == 4
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert endpoint.in_flight == 0


# -- the command -------------------------------------------------------------------------------


WITHOUT_RATE = ["--data", "d", "--parameters", "3.35e8", "--batch-tokens", "16384"]
REQUIRED = [*WITHOUT_RATE, "--queries-a-second", "10"]


@pytest.mark.parametrize(
    ("extra", "refusal"),
    [
        (["--gpus", "0", "--gpu-hour-usd", "4"], "--gpu-hour-usd would be ignored"),
        (["--gpus", "0", "--provider-model", ec.PROVIDER_SMALL], "--provider-model would be"),
        (["--gpus", "1"], "needs --gpu-hour-usd and --line-usd"),
        (["--gpus", "1", "--gpu-hour-usd", "4"], "needs --gpu-hour-usd and --line-usd"),
        (["--gpus", "1", "--gpu-hour-usd", "0", "--line-usd", "1"], "each above 0"),
        (["--gpus", "-1"], "--gpus takes 0, a CPU run, or 1"),
        (["--gpus", "2", "--gpu-hour-usd", "4", "--line-usd", "1"], "--gpus takes 0, a CPU"),
        (["--gpus", "0", "--batch", "33"], "--batch takes 1 to 32"),
        (["--gpus", "0", "--concurrency", "0"], "--concurrency takes a value above 0"),
        (["--gpus", "0", "--windows", "0"], "--windows takes a value above 0"),
        (["--gpus", "0", "--queries", "0"], "--queries takes a value above 0"),
        (["--gpus", "0", "--queries-a-second", "0"], "--queries-a-second takes a value"),
        (
            ["--gpus", "1", "--gpu-hour-usd", "4", "--line-usd", "1", "--provider-model", "m"],
            "has no price",
        ),
    ],
)
def test_the_command_refuses_what_it_cannot_price_or_send(
    extra: list[str], refusal: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as refused:
        ec.parse_args([*REQUIRED, *extra])
    assert refused.value.code == ec.REFUSED
    assert refusal in capsys.readouterr().err


def test_the_command_needs_the_query_rate(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        ec.parse_args([*WITHOUT_RATE, "--gpus", "0"])
    assert refused.value.code == ec.REFUSED
    assert "required: --queries-a-second" in capsys.readouterr().err


def test_a_deployment_on_the_prefix_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    served = FakeNGramEmbedder(dim=3072)
    monkeypatch.setattr(settings, "embedding_model", served.model_name)
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_provider", "")
    monkeypatch.setattr(settings, "content_embedding_base_url", "")
    monkeypatch.setattr(settings, "content_embedding_model", "")
    monkeypatch.setattr(content_embedding, "get_embedder", lambda: served)
    assert isinstance(content_embedding.content_embedder(settings.content_model()), PrefixEmbedder)
    with pytest.raises(SystemExit) as refused:
        ec.main([*REQUIRED, "--gpus", "0"])
    assert refused.value.code == ec.REFUSED
    assert "LOOM_CONTENT_EMBEDDING_PROVIDER=compatible" in capsys.readouterr().err


def test_a_gpu_run_needs_the_models_context(
    self_hosted: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    self_hosted.setattr(settings, "content_embedding_max_input_tokens", 0)
    with pytest.raises(SystemExit) as refused:
        ec.main([*REQUIRED, "--gpus", "1", "--gpu-hour-usd", "4", "--line-usd", "0.0028"])
    assert refused.value.code == ec.REFUSED
    assert "needs LOOM_CONTENT_EMBEDDING_MAX_INPUT_TOKENS" in capsys.readouterr().err


def test_content_settings_that_name_no_url_are_refused(
    self_hosted: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    self_hosted.setattr(settings, "content_embedding_base_url", "")
    with pytest.raises(SystemExit) as refused:
        ec.main([*REQUIRED, "--gpus", "0"])
    assert refused.value.code == ec.REFUSED
    assert re.search(
        "the content settings name no usable endpoint: .*BASE_URL", capsys.readouterr().err
    )


def _run(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    out: Path,
    first_query_s: float = 0,
    queries_a_second: float = 10,
) -> tuple[int, dict[str, Any]]:
    # A batch call takes 50 ms, so the toy corpus's few hundred tokens embed far below the
    # tokens a second that beat the provider's price on one GPU. Three queries at 10 a
    # second take 0.3 s, so a wakeup a few milliseconds late still sends them within 5% of
    # the asked rate.
    client = _serve(monkeypatch, Endpoint(batch_s=0.05, first_query_s=first_query_s))
    asked = ["--queries", "3", "--queries-a-second", str(queries_a_second)]
    try:
        code = ec.main([*argv, *asked, "--out", str(out)])
    finally:
        asyncio.run(client.aclose())
    return code, json.loads(out.read_text())


def test_a_cpu_run_reports_its_counts_and_gives_no_verdict(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), "--parameters", "3.35e8", "--batch-tokens", "16384"]
    code, found = _run([*argv, "--gpus", "0", "--windows", "5"], self_hosted, tmp_path / "r.json")
    assert code == 0 and found["verdict"] is None
    assert found["instrument"] | {"corpus": "-"} == {
        "model": MODEL,
        "dims": 1024,
        "parameters": 335_000_000,
        "batch_tokens": 16384,
        "content_embedding_max_input_tokens": 512,
        "gpus": 0,
        "dataset": "toy",
        "corpus": "-",
        "windows": 5,
    }
    assert found["params"] == {
        "concurrency": 16,
        "batch": 32,
        "queries": 3,
        "queries_a_second": 10.0,
    }
    metrics = found["metrics"]
    assert metrics["inputs"] == 5 and metrics["endpoint_tokens"] == 5
    assert metrics["queries"] == 3
    assert metrics["queries_a_second_offered"] == pytest.approx(10, rel=0.05)
    assert metrics["ingest_cpu_share"] >= 0 and metrics["query_cpu_share"] >= 0
    assert "dollars_a_million" not in metrics


def test_a_cpu_run_that_answers_every_input_is_correct_for_rung_l(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), "--parameters", "3.35e8", "--batch-tokens", "16384"]
    code, found = _run([*argv, "--gpus", "0", "--windows", "5"], self_hosted, tmp_path / "r.json")
    assert code == 0 and found["correct"] is True
    # The report read whole is the section rung L's embedder line reads.
    line = gates.line_of("embedder", "L")
    assert line({"embedder": found}, gates.Model()).verdict == "pass"


@pytest.mark.parametrize(
    ("answered", "query_ms"), [(4, [1.0, 1.0, 1.0]), (5, [1.0, 1.0])], ids=["window", "query"]
)
def test_a_run_short_of_an_answer_is_not_correct(answered: int, query_ms: list[float]) -> None:
    run = ec.Run(
        seconds=1.0,
        inputs=5,
        answered=answered,
        tokens=50,
        endpoint_tokens=5,
        query_ms=query_ms,
        offered=10.0,
        ingest_cpu_share=0.1,
        query_cpu_share=0.1,
    )
    args = argparse.Namespace(gpus=0, concurrency=1, batch=4, queries=3, queries_a_second=10.0)
    found = ec.report(run, args, {})
    assert found["correct"] is False
    line = gates.line_of("embedder", "L")
    assert line({"embedder": found}, gates.Model()).verdict == "fail"


GPU_RUN = ["--parameters", "3.35e8", "--batch-tokens", "16384", "--gpus", "1"]
PRICES = ["--gpu-hour-usd", "4", "--line-usd", "0.0028"]


def test_a_gpu_run_prices_its_tokens_and_judges_them(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), *GPU_RUN, *PRICES]
    code, found = _run(argv, self_hosted, tmp_path / "r.json")
    metrics, judged = found["metrics"], found["verdict"]
    rate = metrics["tokens_a_second"]
    assert metrics["dollars_a_million"] == pytest.approx(4 / (rate * 3600) * 1e6, rel=1e-3)
    assert metrics["dollars_a_million"] > 0.02
    assert judged == {
        "outcome": "provider",
        "gpu_hour_usd": 4.0,
        "line_usd": 0.0028,
        "provider_model": "text-embedding-3-small",
        "provider_usd": pytest.approx(0.02),
        "query_p99_line_ms": 30.0,
        "harness_cpu_share_line": 0.8,
        "offered_share_line": 0.95,
    }
    assert code == 1
    assert "fails: it costs more a million tokens than text-embedding-3-small" in (
        capsys.readouterr().err
    )


NO_WINDOW = "no passage in corpus.jsonl has a title or text"
NO_JUDGED_QUERY = "no query in queries.jsonl has a test judgement"


@pytest.mark.parametrize(
    ("docs", "queries", "said"),
    [
        ([], QUERIES, NO_WINDOW),
        ([{"_id": "d0", "title": "", "text": ""}], QUERIES, NO_WINDOW),
        (DOCS, [{"_id": "q9", "text": "what is nine"}], NO_JUDGED_QUERY),
    ],
    ids=["no-row", "blank-passage", "no-judged-query"],
)
@pytest.mark.parametrize("run", [["--gpus", "0"], ["--gpus", "1", *PRICES]], ids=["cpu", "gpu"])
def test_a_dataset_with_no_window_or_no_judged_query_is_refused_before_anything_is_sent(
    docs: Sequence[dict[str, str]],
    queries: Sequence[dict[str, str]],
    said: str,
    run: list[str],
    self_hosted: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = _dataset(tmp_path / "toy", docs=docs, queries=queries)
    endpoint = Endpoint()
    client = _serve(self_hosted, endpoint)
    argv = ["--data", str(data), "--parameters", "3.35e8", "--batch-tokens", "16384", *run]
    try:
        with pytest.raises(SystemExit) as refused:
            ec.main([*argv, "--queries", "2", "--queries-a-second", "1000"])
    finally:
        asyncio.run(client.aclose())
    assert refused.value.code == ec.REFUSED
    assert said in capsys.readouterr().err
    assert endpoint.batches == [] and endpoint.queries == []


def test_a_failed_run_closes_the_client_only_after_every_call_ended(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    queries = [{"_id": "q0", "text": "what is a"}, {"_id": "q1", "text": "what is bad"}]
    data = _dataset(tmp_path / "toy", queries=queries)
    endpoint = Failing(slow="what is")  # the batch calls answer at once
    client = _serve(self_hosted, endpoint)
    in_flight_at_close: list[int] = []

    async def aclose() -> None:
        in_flight_at_close.append(endpoint.in_flight)
        await _http.aclose()

    self_hosted.setattr(ec, "aclose", aclose)
    argv = ["--data", str(data), "--parameters", "3.35e8", "--batch-tokens", "16384"]
    try:
        with pytest.raises(MalformedEmbedding):
            ec.main([*argv, "--gpus", "0", "--queries", "4", "--queries-a-second", "1000"])
    finally:
        asyncio.run(client.aclose())
    assert in_flight_at_close == [0]


@pytest.mark.parametrize(
    ("dollars", "first_query_s", "outcome", "code"),
    [
        (0.001, 0, "pass", 0),
        (0.01, 0, "reprice", 4),  # between the line and the provider's price
        (0.001, 0.05, "slow", 1),  # one query of three past 30 ms: the p99, not the p50
    ],
)
def test_a_gpu_run_under_the_provider_price_is_judged_on_the_line_and_the_p99(
    dollars: float,
    first_query_s: float,
    outcome: str,
    code: int,
    self_hosted: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The mock endpoint answers every other query at once, well within 30 ms.
    self_hosted.setattr(ec, "dollars_a_million", lambda a_gpu, usd: dollars)
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), *GPU_RUN, *PRICES]
    exit_code, found = _run(argv, self_hosted, tmp_path / "r.json", first_query_s)
    assert found["metrics"]["dollars_a_million"] == dollars
    assert (found["verdict"]["outcome"], exit_code) == (outcome, code)


@pytest.mark.parametrize(
    ("shares", "dollars", "first_query_s", "outcome", "code"),
    [
        # Both phases bound by the harness, within both lines: the run passes.
        ((0.9, 0.9), 0.001, 0, "pass", 0),
        # A miss on the figure of the phase the harness bound gives no verdict...
        ((0.9, 0.1), 0.01, 0, "harness", 3),
        ((0.9, 0.1), 0.03, 0, "harness", 3),
        ((0.1, 0.9), 0.001, 0.05, "harness", 3),
        # ...and a miss on the other phase's figure stands...
        ((0.9, 0.1), 0.001, 0.05, "slow", 1),
        ((0.1, 0.9), 0.01, 0, "reprice", 4),
        # ...apart from the line's beside a p99 the harness bound past 30 ms.
        ((0.1, 0.9), 0.01, 0.05, "harness", 3),
    ],
)
def test_each_phase_cpu_share_gates_only_its_own_figure(
    shares: tuple[float, float],
    dollars: float,
    first_query_s: float,
    outcome: str,
    code: int,
    self_hosted: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The harness's CPU share each phase reads: the batch calls', then the queries'.
    read = iter(shares)
    measured = ec.phase

    async def phase(work: Awaitable[Any]) -> tuple[Any, float, float]:
        result, seconds, _ = await measured(work)
        return result, seconds, next(read)

    self_hosted.setattr(ec, "phase", phase)
    self_hosted.setattr(ec, "dollars_a_million", lambda a_gpu, usd: dollars)
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), *GPU_RUN, *PRICES]
    exit_code, found = _run(argv, self_hosted, tmp_path / "r.json", first_query_s)
    metrics = found["metrics"]
    assert (metrics["ingest_cpu_share"], metrics["query_cpu_share"]) == shares
    assert (found["verdict"]["outcome"], exit_code) == (outcome, code)
    if outcome == "harness":
        assert "gives no verdict" in capsys.readouterr().err


def test_queries_sent_short_of_the_rate_give_no_verdict(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # No event loop sends three queries within the three microseconds a million a second
    # asks for.
    self_hosted.setattr(ec, "dollars_a_million", lambda a_gpu, usd: 0.001)
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), *GPU_RUN, *PRICES]
    exit_code, found = _run(argv, self_hosted, tmp_path / "r.json", queries_a_second=1e6)
    assert found["metrics"]["queries_a_second_offered"] < 0.95e6
    assert (found["verdict"]["outcome"], exit_code) == ("harness", 3)
