"""The self-hosted content embedder's cost check (`bench/embedder_cost.py`): a million
tokens priced from a GPU hour and the tokens a second it embeds, the verdict at each of its
lines, the mixed load sent through the content embedder's own client, and the command's
refusals. Until the check and the answer-quality comparison pass, content's default embedder
is the provider's."""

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
    """An OpenAI-compatible endpoint that records each request's inputs and answers with
    a usage count of one token an input. A batch call waits for a query and a query for a
    batch call, so the first query is answered while a batch call is in flight."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.batches: list[list[str]] = []
        self.queries: list[str] = []
        self.in_flight = 0
        self.in_flight_at_first_query: int | None = None
        self.asked = asyncio.Event()
        self.ingesting = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        if self.status != 200:
            return httpx.Response(self.status)
        if len(texts) == 1 and texts[0].startswith("what is"):
            self.queries.append(texts[0])
            await asyncio.wait_for(self.ingesting.wait(), timeout=5)
            if self.in_flight_at_first_query is None:
                self.in_flight_at_first_query = self.in_flight
            self.asked.set()
        else:
            self.batches.append(texts)
            self.in_flight += 1
            self.ingesting.set()
            await asyncio.wait_for(self.asked.wait(), timeout=5)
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


# -- the mixed load ----------------------------------------------------------------------------


async def test_each_window_goes_once_in_batch_calls_with_queries_sent_while_they_run(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    inputs = [f"window {i} " + "word " * i for i in range(10)]
    queries = ["what is one", "what is two"]
    endpoint = Endpoint()
    async with _serve(self_hosted, endpoint):
        embedder = content_embedding.content_embedder()
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        run = await ec.measure(embedder, inputs, queries, ec.Load(3, 4, 1000.0))
    assert sorted(t for batch in endpoint.batches for t in batch) == sorted(inputs)
    assert sorted(len(batch) for batch in endpoint.batches) == [2, 4, 4]
    assert (endpoint.in_flight_at_first_query or 0) >= 1
    assert run.inputs == 10 and len(run.query_ms) == len(endpoint.queries) >= 1
    assert endpoint.queries[:2] == queries[: len(endpoint.queries[:2])]
    asked = sum(count_tokens(q) for q in endpoint.queries)
    assert run.tokens == sum(count_tokens(t) for t in inputs) + asked
    assert run.endpoint_tokens == 10 + len(endpoint.queries)
    assert run.seconds > 0 and all(ms >= 0 for ms in run.query_ms)


async def test_an_endpoint_that_is_down_fails_the_run(self_hosted: pytest.MonkeyPatch) -> None:
    async with _serve(self_hosted, Endpoint(status=503)):
        embedder = content_embedding.content_embedder()
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        with pytest.raises(ProviderUnavailableError):
            await ec.measure(embedder, ["a window"], ["what is it"], ec.Load(1, 1, 10.0))


# -- the command -------------------------------------------------------------------------------


REQUIRED = ["--data", "d", "--parameters", "3.35e8", "--batch-tokens", "16384"]


@pytest.mark.parametrize(
    ("extra", "refusal"),
    [
        (["--gpus", "0", "--gpu-hour-usd", "4"], "--gpu-hour-usd would be ignored"),
        (["--gpus", "1"], "needs --gpu-hour-usd and --line-usd"),
        (["--gpus", "1", "--gpu-hour-usd", "4"], "needs --gpu-hour-usd and --line-usd"),
        (["--gpus", "1", "--gpu-hour-usd", "0", "--line-usd", "1"], "each above 0"),
        (["--gpus", "0", "--batch", "33"], "--batch takes 1 to 32"),
        (["--gpus", "0", "--concurrency", "0"], "above 0"),
        (["--gpus", "0", "--windows", "0"], "above 0"),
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
    assert isinstance(content_embedding.content_embedder(), PrefixEmbedder)
    with pytest.raises(SystemExit, match="LOOM_CONTENT_EMBEDDING_PROVIDER=compatible"):
        ec.main([*REQUIRED, "--gpus", "0"])


def test_content_settings_that_name_no_model_are_refused(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    self_hosted.setattr(settings, "content_embedding_base_url", "")
    with pytest.raises(SystemExit, match="the content settings name no endpoint: .*BASE_URL"):
        ec.main([*REQUIRED, "--gpus", "0"])


def _run(argv: list[str], monkeypatch: pytest.MonkeyPatch, out: Path) -> tuple[int, dict[str, Any]]:
    client = _serve(monkeypatch, Endpoint())
    try:
        code = ec.main([*argv, "--out", str(out)])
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
    assert found["params"] == {"concurrency": 16, "batch": 32, "queries_a_second": 10.0}
    metrics = found["metrics"]
    assert metrics["inputs"] == 5 and metrics["endpoint_tokens"] == 5 + metrics["queries"]
    assert "dollars_a_million" not in metrics


def test_a_gpu_run_prices_its_tokens_and_judges_them(
    self_hosted: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _dataset(tmp_path / "toy")
    argv = ["--data", str(data), "--parameters", "3.35e8", "--batch-tokens", "16384"]
    prices = ["--gpus", "2", "--gpu-hour-usd", "4", "--line-usd", "0.0028"]
    code, found = _run([*argv, *prices], self_hosted, tmp_path / "r.json")
    metrics, judged = found["metrics"], found["verdict"]
    a_gpu = metrics["tokens_a_second_a_gpu"]
    assert a_gpu == pytest.approx(metrics["tokens_a_second"] / 2, rel=1e-3)
    assert metrics["dollars_a_million"] == pytest.approx(4 / (a_gpu * 3600) * 1e6, rel=1e-3)
    assert judged | {"outcome": "-"} == {
        "outcome": "-",
        "gpu_hour_usd": 4.0,
        "line_usd": 0.0028,
        "provider_model": "text-embedding-3-small",
        "provider_usd": pytest.approx(0.02),
        "query_p99_line_ms": 30.0,
    }
    assert judged["outcome"] == ec.verdict(
        metrics["dollars_a_million"], metrics["query_p99_ms"], line=0.0028, provider=0.02
    )
    assert code == (0 if judged["outcome"] == "pass" else 1)
    assert ec.OUTCOMES[judged["outcome"]].format(**judged) in capsys.readouterr().err
