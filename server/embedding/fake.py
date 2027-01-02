"""FakeNGramEmbedder: deterministic, network-free; the dev and test default.

Character trigrams of the lowercased text, each hashed (MD5) into one of
`dim` buckets, then L2-normalised. The same text gives the same vector in
every process; texts sharing trigrams score high cosine. It ranks nothing
like a real model, so production sets `LOOM_EMBEDDING_MODEL`. It limits inputs as a
hosted model does (8,191 tokens), so a path that would send a provider an input past its
limit fails here too, and counts four characters a token, its own count: it reads no
tokenizer file, which keeps it network-free.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
from typing import ClassVar

from server.core.embedding_space import served_label
from server.embedding import _provider, routed
from server.embedding._cache import cached_embed
from server.embedding.normalize import query_text
from server.llm import customer


def fake_model_name(dim: int) -> str:
    """The stored label of the deterministic embedder at this width."""
    return served_label("fake", "", dim)


class FakeNGramEmbedder:
    # The module that reports this client's usage (usage meter); "": it sends no provider
    # request.
    usage_reporter: ClassVar[str] = ""
    # A route's answers are kept as the endpoint sends them (`routed`).
    route_unit: ClassVar[bool] = False
    # The role of the route that stands in for it: the deployment's embedder.
    route_role: str = "served"
    # Not a setting: the most tokens one input may hold, a hosted model's.
    max_input_tokens: ClassVar[int] = 8191

    def __init__(self, *, dim: int = 1024, space: str = "") -> None:
        self.dim = dim
        self.model_name = fake_model_name(dim)
        # The embedding space it serves, for an org's route (`routed`); '' for none.
        self.space = space

    def count_tokens(self, text: str) -> int:
        return len(text) // 4 + 1

    def route_model(self) -> str:
        return self.model_name

    def route_dimensions(self) -> int | None:
        return None  # the width is in the model's name

    async def embed(self, text: str) -> list[float]:
        # Queries are whitespace-normalised like the real providers';
        # `embed_many` (the write path) is raw. It checks the call's customer
        # as a metered provider would, so a path that names none fails in tests.
        # It caches nothing of its own; a routed call caches under its route's model.
        await customer.require()
        text = query_text(_provider.fit_query(self, text))
        async with routed.call(self, query=True) as model:
            if model is None:
                return self._embed_raw(text)
            vec, _ = await cached_embed(model, text, self._send_one, dim=self.dim)
            return vec

    async def _send_one(self, text: str) -> list[float]:
        return (await routed.send(self, [text], self._vectors))[0]

    async def _vectors(self, texts: list[str]) -> list[list[float]]:
        # A batch of long windows hashes for seconds: off the loop, as a provider's call
        # leaves it free.
        return await asyncio.to_thread(lambda: [self._embed_raw(t) for t in texts])

    def _embed_raw(self, text: str) -> list[float]:
        text = text.lower().strip()
        vec = [0.0] * self.dim
        if len(text) < 3:
            # Pad so a one- or two-character text still has a trigram.
            text = text + "   "
        for i in range(len(text) - 2):
            trigram = text[i : i + 3]
            bucket = (
                int.from_bytes(hashlib.md5(trigram.encode("utf-8")).digest()[:4], "big") % self.dim
            )
            vec[bucket] += 1.0
        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0:
            vec = [x / norm for x in vec]
        return vec

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        """One vector per raw text, in input order; a text past the limit refuses the call."""
        await customer.require()
        for text in texts:
            _provider.check_size(
                text, self.max_input_tokens, self.model_name, count=self.count_tokens
            )
        async with routed.call(self, query=False) as model:
            if model is None:
                return await self._vectors(texts)
            return await routed.cached_many(self, model, texts, self._vectors)

    async def _embed_document_raw(self, text: str) -> list[float]:
        """One document's vector, raw, as `embed_many` stores it: a rebuild embeds with it."""
        return (await self.embed_many([text]))[0]
