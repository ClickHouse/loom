"""How the OpenAI embedder cuts one `embed_many` call into provider requests: up to
2,000 inputs and 150,000 tokens a request, `embedding_request_concurrency` requests
at once, every input size-checked before the first request, vectors back in input
order."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from server.embedding import _cache
from server.embedding._provider import EmbedderInputTooLarge, count_tokens
from server.observability import provider_health as ph
from server.settings import settings


class _Resp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _Client:
    """Answers each request with one vector per input whose first value is the
    input's number (`t<i>`), and records each request's inputs and the most
    requests it held at once."""

    def __init__(self, fail_request: int | None = None) -> None:
        self.calls: list[list[str]] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self.fail_request = fail_request

    async def post(self, url, *, json, headers):
        texts = list(json["input"])
        self.calls.append(texts)
        number = len(self.calls)
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            for _ in range(3):
                await asyncio.sleep(0)
        finally:
            self.in_flight -= 1
        if number == self.fail_request:
            request = httpx.Request("POST", url)
            raise httpx.HTTPStatusError(
                "400", request=request, response=httpx.Response(400, request=request)
            )
        data = [
            {"index": i, "embedding": [float(t.split()[0][1:]), 0.0, 1.0]}
            for i, t in enumerate(texts)
        ]
        return _Resp({"data": data, "usage": {"total_tokens": len(texts)}})


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    ph.reset()
    _cache._cache.clear()
    yield
    ph.reset()
    _cache._cache.clear()


def _embedder(monkeypatch: pytest.MonkeyPatch, client: _Client):
    from server.embedding import openai as mod

    monkeypatch.setattr(mod, "_http_client", lambda: client)
    monkeypatch.setattr(mod, "_raise_for_status", lambda resp, name: None)
    return mod.OpenAIEmbedder(model="text-embedding-3-small", dim=3)


def _texts(n: int, filler: str = "") -> list[str]:
    return [f"t{i} {filler}".rstrip() for i in range(n)]


async def test_4500_texts_make_three_requests_in_input_order(monkeypatch) -> None:
    client = _Client()
    emb = _embedder(monkeypatch, client)
    texts = _texts(4500)
    vectors = await emb.embed_many(texts)
    assert [len(c) for c in client.calls] == [2000, 2000, 500]
    assert [c for call in client.calls for c in call] == texts
    assert [v[0] for v in vectors] == [float(i) for i in range(4500)]


async def test_a_request_holds_at_most_150000_tokens(monkeypatch) -> None:
    """Half of the 300,000 tokens OpenAI takes in one request, so long texts make
    smaller requests than 2,000 inputs."""
    client = _Client()
    emb = _embedder(monkeypatch, client)
    texts = _texts(700, "word " * 800)
    vectors = await emb.embed_many(texts)
    assert len(client.calls) > 1
    assert all(sum(count_tokens(t) for t in call) <= 150_000 for call in client.calls)
    assert [c for call in client.calls for c in call] == texts
    assert [v[0] for v in vectors] == [float(i) for i in range(700)]


async def test_an_oversized_input_fails_the_call_before_any_request(monkeypatch) -> None:
    client = _Client()
    emb = _embedder(monkeypatch, client)
    with pytest.raises(EmbedderInputTooLarge):
        await emb.embed_many([*_texts(2500), "word " * 20_000])
    assert client.calls == []


@pytest.mark.parametrize("concurrency", [1, 4])
async def test_requests_go_out_up_to_the_concurrency_setting_at_once(
    monkeypatch, concurrency: int
) -> None:
    monkeypatch.setattr(settings, "embedding_request_concurrency", concurrency)
    client = _Client()
    emb = _embedder(monkeypatch, client)
    vectors = await emb.embed_many(_texts(9000))
    assert len(client.calls) == 5
    assert client.most_in_flight == concurrency
    assert [v[0] for v in vectors] == [float(i) for i in range(9000)]


async def test_a_failed_request_fails_the_call_and_sends_no_later_wave(monkeypatch) -> None:
    monkeypatch.setattr(settings, "embedding_request_concurrency", 2)
    client = _Client(fail_request=1)
    emb = _embedder(monkeypatch, client)
    with pytest.raises(httpx.HTTPStatusError):
        await emb.embed_many(_texts(5000))
    assert len(client.calls) == 2


async def test_one_at_a_time_stops_at_the_first_failed_request(monkeypatch) -> None:
    monkeypatch.setattr(settings, "embedding_request_concurrency", 1)
    client = _Client(fail_request=1)
    emb = _embedder(monkeypatch, client)
    with pytest.raises(httpx.HTTPStatusError):
        await emb.embed_many(_texts(5000))
    assert len(client.calls) == 1
