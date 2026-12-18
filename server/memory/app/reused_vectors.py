"""An embedder that remembers each text's vector, for a write that starts over under
the Postgres authority (`memory.set`, `memory.bulk_set`): no text is embedded twice."""

from __future__ import annotations

from typing import Any

from server.embedding.documents import document_vectors
from server.embedding.embedder import input_token_limit


class ReusedVectors:
    def __init__(self, embedder: Any) -> None:
        self._embedder = embedder
        self._queries: dict[str, list[float]] = {}
        self._documents: dict[str, list[float]] = {}
        self.model_name = embedder.model_name
        self.dim = embedder.dim

    @property
    def max_input_tokens(self) -> int | None:
        return input_token_limit(self._embedder)

    def count_tokens(self, text: str) -> int:
        count: int = self._embedder.count_tokens(text)
        return count

    async def embed(self, text: str) -> list[float]:
        if text not in self._queries:
            self._queries[text] = await self._embedder.embed(text)
        return self._queries[text]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        missing = list(dict.fromkeys(t for t in texts if t not in self._documents))
        if missing:
            vectors = await document_vectors(self._embedder, missing, path="memory")
            self._documents.update(zip(missing, vectors, strict=True))
        return [self._documents[t] for t in texts]
