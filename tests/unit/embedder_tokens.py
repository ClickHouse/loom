"""An embedder with a tokenizer of its own, a small input limit and a call ledger, for tests
of what reaches an embedder and what is cut or refused before it.

Its tokenizer counts each run of word characters as one token, and each other
non-space character (a CJK character, a punctuation mark) as one, plus two special
tokens, as a real model's tokenizer counts dense text more finely than prose."""

from __future__ import annotations

import hashlib
import math
import re

import pytest

from server.core.errors import ProviderUnavailableError
from server.embedding._provider import check_size, fit_query

_TOKEN = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
SPECIAL_TOKENS = 2


def unit_vector(text: str, dim: int) -> list[float]:
    """A deterministic unit vector of `text`."""
    digest = hashlib.sha256(text.encode()).digest()
    raw = [digest[i % len(digest)] - 127.5 for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in raw)) or 1.0
    return [x / norm for x in raw]


class TokenEmbedder:
    """`calls` holds the texts of every `embed_many` call that reached the provider;
    `down` makes every call fail as an outage."""

    def __init__(self, limit: int = 64, dim: int = 8) -> None:
        self.model_name = "token-test-embedder"
        self.max_input_tokens = limit
        self.dim = dim
        self.calls: list[list[str]] = []
        self.down = False

    def count_tokens(self, text: str) -> int:
        return len(_TOKEN.findall(text)) + SPECIAL_TOKENS

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([fit_query(self, text)]))[0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if self.down:
            raise ProviderUnavailableError(
                "the token-test embedder is down", provider="test", model=self.model_name
            )
        for text in texts:
            check_size(text, self.max_input_tokens, self.model_name, count=self.count_tokens)
        self.calls.append(list(texts))
        return [unit_vector(text, self.dim) for text in texts]


def count_embed_inputs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, str]]]:
    """Records the attributes of each loom.embed.inputs_cut ("cut") and
    loom.embed.inputs_refused ("refused") increment."""
    from server.observability import metrics

    seen: dict[str, list[dict[str, str]]] = {"cut": [], "refused": []}

    class _Counter:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            seen[self.kind].extend([dict(attributes or {})] * amount)

    monkeypatch.setattr(metrics, "_embed_inputs_cut", _Counter("cut"))
    monkeypatch.setattr(metrics, "_embed_inputs_refused", _Counter("refused"))
    return seen
