"""Plumbing the embedding providers share: the retry policy, the input-size guard and
the reading of a provider's length answer, the query cut, answer validation and the
process-cache split of a batch."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any, Protocol

import httpx
from tenacity import AsyncRetrying

from server.clients import _retry
from server.core.errors import ProviderUnavailableError
from server.core.token_counter import TokenCounter, fit_text


class EmbedderInputTooLarge(ValueError):
    """An input past its embedder's limit, refused rather than cut: by Loom's own count
    before the call, or by the provider's answer to a request of that one input."""


class MalformedEmbedding(RuntimeError):
    """The provider answered 2xx with something that is not the vector asked for."""


def vector(values: Iterable[Any], width: int | None) -> list[float]:
    """The provider's vector as floats, refused when it is empty, of another
    `width` than the request pinned, or holds NaN/inf: any of those would be
    stored, cached and ranked as if it were an embedding of the text."""
    vec = [float(x) for x in values]
    if not vec:
        raise MalformedEmbedding("provider returned an empty embedding")
    if width and len(vec) != width:
        raise MalformedEmbedding(
            f"provider returned {len(vec)} dims; the request asked for {width}"
        )
    if not all(math.isfinite(x) for x in vec):
        raise MalformedEmbedding("provider returned a non-finite embedding value")
    return vec


def retrying() -> AsyncRetrying:
    """`embedding_retry_attempts` attempts, backoff capped at `embedding_retry_max_wait_s`."""
    from server.settings import settings

    return _retry.retrying(
        attempts=settings.embedding_retry_attempts,
        max_wait_s=settings.embedding_retry_max_wait_s,
    )


class _TokenEncoder(Protocol):
    def encode(self, text: str) -> list[int]: ...


@lru_cache(maxsize=1)
def _encoder() -> _TokenEncoder | None:
    try:
        import tiktoken

        enc: _TokenEncoder = tiktoken.get_encoding("cl100k_base")
        return enc
    except Exception:  # noqa: BLE001 — tiktoken is optional; count approximately
        return None


def count_tokens(text: str) -> int:
    """cl100k token count, or ~4 chars/token when tiktoken is unavailable."""
    enc = _encoder()
    return len(enc.encode(text)) if enc is not None else len(text) // 4 + 1


def check_size(
    text: str, limit: int, model: str, *, count: Callable[[str], int] = count_tokens
) -> int:
    """Refuses `text` past `limit` tokens by `count` (EmbedderInputTooLarge, counted as
    loom.embed.inputs_refused); returns the tokens the request budget counts for it:
    tiktoken's count, else its UTF-8 bytes.

    Without tiktoken the bytes are an upper bound on the cl100k count, because a byte-level
    BPE token holds at least one byte, where the len/4 estimate counts Chinese, Japanese or
    Korean text at about a quarter of its tokens."""
    n = count(text)
    if n > limit:
        from server.observability.metrics import record_embed_input_refused

        record_embed_input_refused(model)
        raise EmbedderInputTooLarge(
            f"input is {n} tokens; {model} max is {limit}. "
            "Chunk the text or use a model with a larger context window."
        )
    return n if _encoder() is not None else len(text.encode())


def fit_query(embedder: TokenCounter, text: str) -> str:
    """A query as it is embedded: cut to the embedder's limit with the truncation mark,
    counted as loom.embed.inputs_cut{path="query"}. A query is cut, never refused, so a
    long one still searches by its head."""
    fitted, cut = fit_text(text, embedder, embedder.max_input_tokens)
    if cut:
        from server.observability.metrics import record_embed_input_cut

        record_embed_input_cut("query")
    return fitted


# httpx's HTTPStatusError carries only "Client error '400 Bad Request' for
# url ..." — the provider's "maximum context length" body never reaches the
# message. An embeddings endpoint's 400 is, in practice, a length rejection
# (the model name and key are fixed per process), so `embed_shrinking` treats it
# as one: a genuinely different 400 shrinks a few times and then raises unchanged.
# A refusal costs more than a shorter retry, so `length_refusal` also needs the
# provider's own words, and excludes a refused key (Gemini answers one with a 400).
_TOO_LONG_MARKERS = (
    "context length",
    "maximum context",
    "too large",
    "tokens",
    "400 bad request",
)


def looks_too_long(exc: BaseException) -> bool:
    # A rate limit or an overload is retried, never shrunk: OpenAI's tokens-per-minute
    # 429 names `type=tokens`, and a shorter text would succeed on the next call.
    if isinstance(exc, ProviderUnavailableError) or _retry.is_retryable(exc):
        return False
    msg = str(exc).lower()
    return any(m in msg for m in _TOO_LONG_MARKERS)


# Words a provider's answer uses for an input past the model's limit. A bare 400 names
# none of them: it may refuse a parameter, a key or the request's shape as well.
_LENGTH_WORDS = (
    "context length",
    "context_length",
    "maximum context",
    "too long",
    "too large",
    "tokens",
)


def length_refusal(exc: BaseException) -> bool:
    """Whether `exc` is a length answer: Loom's refusal, or a provider's answer whose own
    words, in its message or its error body, name the input's length, and that is not a
    refused key or a retried failure. The one test a caller that sends many inputs applies
    to its embedding call's error."""
    from server.clients._http_errors import provider_error_detail, refused_credentials

    if isinstance(exc, EmbedderInputTooLarge):
        return True
    if not looks_too_long(exc) or refused_credentials(exc):
        return False
    words = str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        words = f"{words} {provider_error_detail(exc.response)}"
    return any(w in words.lower() for w in _LENGTH_WORDS)


def refuse_too_long(exc: BaseException, texts: list[str], model: str) -> None:
    """Raises EmbedderInputTooLarge from a provider's length answer to a request of one
    input, so that input fails as an item and is never retried. Returns for any other
    error, and for a request of several inputs, whose answer does not say which one was
    too long: the caller re-raises it unchanged."""
    if len(texts) != 1 or isinstance(exc, EmbedderInputTooLarge) or not length_refusal(exc):
        return
    from server.observability.metrics import record_embed_input_refused

    record_embed_input_refused(model)
    raise EmbedderInputTooLarge(
        f"{model} refused an input as too long ({count_tokens(texts[0])} tokens by Loom's count)"
    ) from exc


def split_cached(
    model: str, texts: list[str]
) -> tuple[list[list[float] | None], list[tuple[int, str]], list[str]]:
    """`(results, misses, hit_texts)` for a batch: `results[i]` is filled from
    the process cache where it can be, `misses` are the `(index, text)` pairs
    left for the provider."""
    from server.embedding._cache import batch_key, lookup
    from server.observability.genai import request_org

    results: list[list[float] | None] = [None] * len(texts)
    misses: list[tuple[int, str]] = []
    hits: list[str] = []
    org = request_org()
    if not org:  # no org to scope by: nothing is shared
        return results, list(enumerate(texts)), hits
    for i, t in enumerate(texts):
        cached = lookup(batch_key(model, t, org))
        if cached is None:
            misses.append((i, t))
        else:
            results[i] = cached
            hits.append(t)
    return results, misses, hits


def store(
    model: str, results: list[list[float] | None], index: int, text: str, vec: list[float]
) -> None:
    """Put one validated provider vector in its batch slot and the process cache."""
    from server.embedding._cache import batch_key, keep
    from server.observability.genai import request_org

    results[index] = vec
    if org := request_org():
        keep(batch_key(model, text, org), vec)


def filled(results: list[list[float] | None]) -> list[list[float]]:
    """The batch's vectors; a slot the provider's answer left empty (two
    entries naming one index) fails the batch rather than returning None."""
    out: list[list[float]] = []
    for r in results:
        if r is None:
            raise MalformedEmbedding("provider answer left a batch slot without a vector")
        out.append(r)
    return out
