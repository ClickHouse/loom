"""A refused embedding credential stubs the batch at once and stops `loom code backfill --embed`
before it starts."""

from __future__ import annotations

import asyncio

import httpx

from server.cli.code_backfill import _credentials_refused
from server.code.app.index import ingest


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.test/v1/embeddings")
    return httpx.HTTPStatusError(
        f"{code} from openai:embeddings: code=invalid_api_key\nbody",
        request=request,
        response=httpx.Response(code, request=request),
    )


class _Refusing:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        raise self.error

    async def embed(self, text: str) -> list[float]:
        raise self.error


def test_a_refused_credential_stubs_the_batch_without_asking_per_text() -> None:
    embedder = _Refusing(_status(401))
    res = asyncio.run(ingest._embed_texts(["a", "b", "c"], embedder))
    assert embedder.calls == 1
    assert res.vectors == {}
    assert sorted(res.failures) == [0, 1, 2]
    assert all("invalid_api_key" in v for v in res.failures.values())


def test_another_provider_error_still_falls_back_per_text() -> None:
    embedder = _Refusing(_status(500))
    res = asyncio.run(ingest._embed_texts(["a", "b"], embedder))
    assert embedder.calls == 3  # the batch, then each text
    assert sorted(res.failures) == [0, 1]


def test_the_backfill_preflight_names_only_a_refused_credential() -> None:
    assert asyncio.run(_credentials_refused(_Refusing(_status(403)))) == (
        "403 from openai:embeddings: code=invalid_api_key"
    )
    assert asyncio.run(_credentials_refused(_Refusing(_status(500)))) == ""
    assert asyncio.run(_credentials_refused(_Refusing(TimeoutError()))) == ""
