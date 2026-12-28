"""The self-hosted content embedder's cost check (`bench/embedder_cost.py`): a million
tokens priced from a GPU hour and the tokens a second it embeds, the verdict at each of its
lines, the batch calls and then the queries sent through the content embedder's own client,
and the command's refusals. Until the check and the answer-quality comparison pass,
content's default embedder is the provider's."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from bench import embedder_cost as ec
from server.core.errors import ProviderUnavailableError
from server.embedding import compatible
from server.embedding import content as content_embedding
from server.embedding._provider import count_tokens
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.prefix import PrefixEmbedder
from server.settings import Settings, settings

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
    monkeypatch.setattr(settings, "embedding_retry_total_s", 1.0)
    monkeypatch.setenv("LOOM_CONTENT_EMBEDDING_API_KEY", "content-test-key")
    return monkeypatch


class Endpoint:
    """An OpenAI-compatible endpoint that records each request's inputs, the batch calls in
    flight, and those in flight when each query arrives, and answers with a usage count of
    one token an input. A batch call takes `batch_s`, so calls sent together overlap, and
    the first query `first_query_s`."""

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
        texts = json.loads(request.content)["input"]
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
        return httpx.Response(200, json={"data": data, "usage": {"total_tokens": len(texts)}})


def _serve(monkeypatch: pytest.MonkeyPatch, endpoint: Endpoint) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))
    monkeypatch.setattr(compatible, "get_model_client", lambda: client)
    return client


def _dataset(root: Path) -> Path:
    (root / "qrels").mkdir(parents=True)
    (root / "corpus.jsonl").write_text("".join(json.dumps(d) + "\n" for d in DOCS))
    (root / "queries.jsonl").write_text("".join(json.dumps(q) + "\n" for q in QUERIES))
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


def test_the_percentile_is_the_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert ec.percentile(values, 0.5) == 50.0
    assert ec.percentile(values, 0.99) == 99.0
    assert ec.percentile(values[:10], 0.99) == 10.0  # under 100 values: the largest
    assert ec.percentile([7.0], 0.5) == 7.0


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
    endpoint = Endpoint()
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        run = await ec.measure(embedder, inputs, queries, ec.Load(3, 4, 3, 1000.0))
    assert sorted(t for batch in endpoint.batches for t in batch) == sorted(inputs)
    assert sorted(len(batch) for batch in endpoint.batches) == [2, 4, 4]
    assert endpoint.most_in_flight == 3  # --concurrency calls at once
    assert endpoint.queries == ["what is one", "what is two", "what is one"]
    assert endpoint.in_flight_at_queries == [0, 0, 0]
    assert run.inputs == 10 and len(run.query_ms) == 3
    # Tokens and the endpoint's count are the batch calls' alone, which the price reads.
    assert run.tokens == sum(count_tokens(t) for t in inputs)
    assert run.endpoint_tokens == 10
    assert run.seconds >= 0.01 and all(ms >= 0 for ms in run.query_ms)


async def test_an_endpoint_that_is_down_fails_the_run(self_hosted: pytest.MonkeyPatch) -> None:
    async with _serve(self_hosted, Endpoint(status=503)):
        embedder = content_embedding.content_embedder(settings.content_model())
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        with pytest.raises(ProviderUnavailableError):
            await ec.measure(embedder, ["a window"], ["what is it"], ec.Load(1, 1, 1, 10.0))


# -- the command -------------------------------------------------------------------------------


REQUIRED = ["--data", "d", "--parameters", "3.35e8", "--batch-tokens", "16384"]


@pytest.mark.parametrize(
    ("extra", "refusal"),
    [
        (["--gpus", "0", "--gpu-hour-usd", "4"], "--gpu-hour-usd would be ignored"),
        (["--gpus", "0", "--provider-model", ec.PROVIDER_SMALL], "--provider-model would be"),
        (["--gpus", "1"], "needs --gpu-hour-usd and --line-usd"),
        (["--gpus", "1", "--gpu-hour-usd", "4"], "needs --gpu-hour-usd and --line-usd"),
        (["--gpus", "1", "--gpu-hour-usd", "0", "--line-usd", "1"], "each above 0"),
        (["--gpus", "-1"], "--gpus takes 0 or more"),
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
    with pytest.raises(SystemExit):
        ec.parse_args([*REQUIRED, *extra])
    assert refusal in capsys.readouterr().err


def test_a_deployment_on_the_prefix_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    served = FakeNGramEmbedder(dim=3072)
    monkeypatch.setattr(settings, "embedding_model", served.model_name)
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_provider", "")
    monkeypatch.setattr(settings, "content_embedding_base_url", "")
    monkeypatch.setattr(settings, "content_embedding_model", "")
    monkeypatch.setattr(content_embedding, "get_embedder", lambda: served)
    assert isinstance(content_embedding.content_embedder(settings.content_model()), PrefixEmbedder)
    with pytest.raises(SystemExit, match="LOOM_CONTENT_EMBEDDING_PROVIDER=compatible"):
        ec.main([*REQUIRED, "--gpus", "0"])


def test_content_settings_that_name_no_url_are_refused(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    self_hosted.setattr(settings, "content_embedding_base_url", "")
    with pytest.raises(
        SystemExit, match="the content settings name no usable endpoint: .*BASE_URL"
    ):
        ec.main([*REQUIRED, "--gpus", "0"])


FEW_QUERIES = ["--queries", "3", "--queries-a-second", "1000"]


def _run(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, out: Path, first_query_s: float = 0
) -> tuple[int, dict[str, Any]]:
    # A batch call takes 50 ms, so the toy corpus's few hundred tokens embed far below the
    # tokens a second that beat the provider's price on 2 GPUs.
    client = _serve(monkeypatch, Endpoint(batch_s=0.05, first_query_s=first_query_s))
    try:
        code = ec.main([*argv, *FEW_QUERIES, "--out", str(out)])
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
        "gpus": 0,
        "dataset": "toy",
        "corpus": "-",
        "windows": 5,
    }
    assert found["params"] == {
        "concurrency": 16,
        "batch": 32,
        "queries": 3,
        "queries_a_second": 1000.0,
    }
    metrics = found["metrics"]
    assert metrics["inputs"] == 5 and metrics["endpoint_tokens"] == 5
    assert metrics["queries"] == 3
    assert "dollars_a_million" not in metrics


GPU_RUN = ["--parameters", "3.35e8", "--batch-tokens", "16384", "--gpus", "2"]
PRICES = ["--gpu-hour-usd", "4", "--line-usd", "0.0028"]


def test_a_gpu_run_prices_its_tokens_and_judges_them(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), *GPU_RUN, *PRICES]
    code, found = _run(argv, self_hosted, tmp_path / "r.json")
    metrics, judged = found["metrics"], found["verdict"]
    a_gpu = metrics["tokens_a_second_a_gpu"]
    assert a_gpu == pytest.approx(metrics["tokens_a_second"] / 2, rel=1e-3)
    assert metrics["dollars_a_million"] == pytest.approx(4 / (a_gpu * 3600) * 1e6, rel=1e-3)
    assert metrics["dollars_a_million"] > 0.02
    assert judged == {
        "outcome": "provider",
        "gpu_hour_usd": 4.0,
        "line_usd": 0.0028,
        "provider_model": "text-embedding-3-small",
        "provider_usd": pytest.approx(0.02),
        "query_p99_line_ms": 30.0,
    }
    assert code == 1
    assert "fails: it costs more a million tokens than text-embedding-3-small" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize(
    ("dollars", "first_query_s", "outcome", "code"),
    [
        (0.001, 0, "pass", 0),
        (0.01, 0, "reprice", 1),  # between the line and the provider's price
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
