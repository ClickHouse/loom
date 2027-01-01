"""How the OpenAI embedder cuts one `embed_many` call into provider requests: up to
2,000 inputs and 300,000 tokens a request, counted with cl100k, sent one after another,
every input size-checked before the first request, vectors back in input order."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from server.embedding import _cache, _provider
from server.embedding._provider import EmbedderInputTooLarge
from server.observability import provider_health as ph


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _Client:
    """Answers each request with one vector per input whose first value is the
    input's number (`t<i>`), and records each request's inputs."""

    def __init__(self, fail_request: int | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail_request = fail_request

    async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> _Resp:
        texts = list(json["input"])
        self.calls.append(texts)
        if len(self.calls) == self.fail_request:
            request = httpx.Request("POST", url)
            raise httpx.HTTPStatusError(
                "400", request=request, response=httpx.Response(400, request=request)
            )
        data = [
            {"index": i, "embedding": [float(t.split()[0][1:]), 0.0, 1.0]}
            for i, t in enumerate(texts)
        ]
        return _Resp({"data": data, "usage": {"total_tokens": len(texts)}})


class _OneTokenPerCharacter:
    def __init__(self) -> None:
        self.encoded: list[str] = []
        self.on_loop: list[bool] = []  # whether each encoding ran on an event loop

    def encode_ordinary(self, text: str) -> list[int]:
        self.encoded.append(text)
        try:
            asyncio.get_running_loop()
            self.on_loop.append(True)
        except RuntimeError:
            self.on_loop.append(False)
        return [ord(c) for c in text]


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    ph.reset()
    _cache._cache.clear()
    yield
    ph.reset()
    _cache._cache.clear()


def _embedder(monkeypatch: pytest.MonkeyPatch, client: _Client) -> Any:
    from server.embedding import openai as mod

    monkeypatch.setattr(mod, "_http_client", lambda: client)
    monkeypatch.setattr(mod, "_raise_for_status", lambda resp, name: None)
    return mod.OpenAIEmbedder(model="text-embedding-3-small", dim=3)


def _texts(n: int, filler: str = "") -> list[str]:
    return [f"t{i} {filler}".rstrip() for i in range(n)]


async def test_4500_texts_make_three_requests_in_input_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    emb = _embedder(monkeypatch, client)
    texts = _texts(4500)
    vectors = await emb.embed_many(texts)
    assert [len(c) for c in client.calls] == [2000, 2000, 500]
    assert [c for call in client.calls for c in call] == texts
    assert [v[0] for v in vectors] == [float(i) for i in range(4500)]


# 204 characters of each, and the number of requests 2,000 of them take. cl100k_base counts
# those of the Chinese, Japanese and Korean entries at 203 to 217 tokens: 2,000 of them hold
# 413,000 to 443,000 tokens. The English one holds about 42.
_FILLERS = {
    "chinese": ("记忆系统保存每个用户的偏好和决定" * 13, 2),
    "japanese": ("記憶はユーザーごとの好みと決定を保存します" * 10, 2),
    "korean": ("메모리는사용자마다선호와결정을저장합니다" * 11, 2),
    "english": ("word " * 800, 1),
}


@pytest.mark.parametrize(("filler", "requests"), _FILLERS.values(), ids=_FILLERS.keys())
async def test_a_request_holds_at_most_300000_cl100k_tokens(
    monkeypatch: pytest.MonkeyPatch, filler: str, requests: int
) -> None:
    """OpenAI refuses a request over 300,000 tokens whole, and no retry fixes that; counted
    with its own tokenizer, in any script, a request holds as many texts as fit."""
    client = _Client()
    emb = _embedder(monkeypatch, client)
    texts = _texts(2000, filler[:204])
    vectors = await emb.embed_many(texts)
    assert len(client.calls) == requests
    assert all(sum(map(_provider.count_tokens, call)) <= 300_000 for call in client.calls)
    assert [c for call in client.calls for c in call] == texts
    assert [v[0] for v in vectors] == [float(i) for i in range(2000)]


async def test_the_request_budget_reuses_the_size_checks_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request budget reuses the count from the size check, so each text is encoded
    once."""
    encoder = _OneTokenPerCharacter()
    monkeypatch.setattr(_provider, "_encoder", lambda: encoder)
    client = _Client()
    emb = _embedder(monkeypatch, client)
    texts = _texts(2000, _FILLERS["chinese"][0][:200])
    await emb.embed_many(texts)
    assert [len(c) for c in client.calls] == [1461, 539]
    assert all(sum(len(t) for t in call) <= 300_000 for call in client.calls)
    assert encoder.encoded == texts


async def test_a_batch_is_counted_off_the_event_loop_and_a_cache_hit_not_at_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact counts of a drain batch would hold the event loop, and a cache hit's tokens
    are only a span's estimate."""
    encoder = _OneTokenPerCharacter()
    monkeypatch.setattr(_provider, "_encoder", lambda: encoder)
    monkeypatch.setattr("server.observability.genai.cache_org", lambda: "acme")
    emb = _embedder(monkeypatch, _Client())
    texts = _texts(50)
    await emb.embed_many(texts)
    assert encoder.on_loop == [False] * 50
    await emb.embed_many(texts)
    assert encoder.encoded == texts


async def test_an_oversized_input_fails_the_call_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    emb = _embedder(monkeypatch, client)
    with pytest.raises(EmbedderInputTooLarge):
        await emb.embed_many([*_texts(2500), "word " * 20_000])
    assert client.calls == []


async def test_a_failed_request_fails_the_call_and_sends_no_later_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(fail_request=1)
    emb = _embedder(monkeypatch, client)
    with pytest.raises(httpx.HTTPStatusError):
        await emb.embed_many(_texts(5000))
    assert len(client.calls) == 1
