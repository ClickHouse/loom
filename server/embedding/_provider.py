"""Plumbing the embedding providers share: the cl100k count, the retry policy, the
input-size guard and the reading of a provider's length answer, the cut of an input to the
limit, answer validation and the process-cache split of a batch."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

import httpx
from tenacity import AsyncRetrying

from server.clients import _retry
from server.core.errors import ProviderUnavailableError, caller_text
from server.core.token_counter import TokenCounter, fit_text

if TYPE_CHECKING:
    import tiktoken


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


def retrying(upstream: str) -> AsyncRetrying:
    """Retries of one call to `upstream` within `embedding_retry_total_s`."""
    from server.settings import settings

    return _retry.retrying(total_s=settings.embedding_retry_total_s, upstream=upstream)


class TokenEncoderUnavailable(ProviderUnavailableError):
    """The cl100k encoding did not load: its BPE file is not where TIKTOKEN_CACHE_DIR
    points and could not be fetched. No other count stands in for it, and nothing is sent.
    It is answered as an embedder that does not answer: an op gets PROVIDER_UNAVAILABLE,
    a probe (`Outage.probe`) goes unanswered, so background work holds its items with no
    attempt spent, and a count after `RELOAD_AFTER_S` tries the file again."""


# Where tiktoken fetches the cl100k BPE file from, and the file's SHA-256, tiktoken's pin
# and the image's (Dockerfile). tiktoken keeps the file in its cache directory under the
# SHA-1 of the address and fetches it only when that file is missing or does not match.
CL100K_URL: Final = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
CL100K_FILE: Final = hashlib.sha1(CL100K_URL.encode(), usedforsecurity=False).hexdigest()
CL100K_SHA256: Final = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
# How long a failed load is answered from memory, so counts under an encoding that cannot
# load do not each read and fetch the file again.
# Not a setting: the fix is the file, which a process that has it loads at once.
RELOAD_AFTER_S: Final = 60.0

_loaded: tiktoken.Encoding | None = None
_failed: tuple[float, str] | None = None  # when the last load failed, and why


def cl100k_path() -> Path | None:
    """Where tiktoken looks for the cl100k file, in its cache directory as it finds that
    directory; None where TIKTOKEN_CACHE_DIR is set empty, or is unset and
    DATA_GYM_CACHE_DIR is set empty, as tiktoken then keeps no file and fetches it at each
    load."""
    where = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR"))
    if where == "":
        return None
    return Path(where or Path(tempfile.gettempdir(), "data-gym-cache"), CL100K_FILE)


def cl100k_cached() -> bool:
    """Whether the cl100k file is where tiktoken looks for it and matches its pin: tiktoken
    then loads it with no fetch."""
    path = cl100k_path()
    try:
        return path is not None and hashlib.sha256(path.read_bytes()).hexdigest() == CL100K_SHA256
    except OSError:
        return False


def cl100k_missing(fix: str) -> str | None:
    """Why tiktoken would fetch the cl100k file at its next load, with its fix, or None
    where the file is cached: the unit session's check and `make cl100k` print it. A missing
    file's fix is the caller's `fix`, as theirs differ: the unit session's is `make cl100k`,
    and the target's, after its own fetch, a writable directory. An empty cache variable's
    is the same for both, as no fetch keeps the file."""
    if cl100k_cached():
        return None
    if (path := cl100k_path()) is None:
        # tiktoken reads DATA_GYM_CACHE_DIR only where TIKTOKEN_CACHE_DIR is not set.
        name = "TIKTOKEN_CACHE_DIR" if "TIKTOKEN_CACHE_DIR" in os.environ else "DATA_GYM_CACHE_DIR"
        return (
            f"{name} is set empty, so tiktoken keeps no cl100k file: unset it or name a directory"
        )
    return f"no file matching the cl100k pin at {path}: {fix}"


def _load() -> tiktoken.Encoding:
    """The cl100k encoding from its file. A fetch of the file passes the outbound host check
    first, as tiktoken's own request is not one the check sees."""
    import tiktoken

    from server.core import hosts
    from server.settings.catalog import url_host

    fix = (
        f"put the file {CL100K_URL} in the directory TIKTOKEN_CACHE_DIR names, as "
        f"{CL100K_FILE}, or let this process fetch it once"
    )
    if not cl100k_cached() and (refused := hosts.egress_check(url_host(CL100K_URL))):
        raise TokenEncoderUnavailable(f"the cl100k encoding did not load ({refused}): {fix}")
    try:
        return tiktoken.get_encoding("cl100k_base")
    except Exception as e:  # any failure to load leaves nothing to count with
        raise TokenEncoderUnavailable(
            f"the cl100k encoding did not load ({caller_text(e)}): {fix}"
        ) from e


def _encoder() -> tiktoken.Encoding:
    """The cl100k encoding, loaded once. A failed load is answered from memory for
    RELOAD_AFTER_S, then tried again."""
    global _loaded, _failed
    if _loaded is not None:
        return _loaded
    if _failed is not None and time.monotonic() - _failed[0] < RELOAD_AFTER_S:
        raise TokenEncoderUnavailable(_failed[1])
    try:
        _loaded = _load()
    except TokenEncoderUnavailable as e:
        _failed = (time.monotonic(), str(e))
        raise
    return _loaded


def encoder_refusal() -> TokenEncoderUnavailable | None:
    """Why the cl100k encoding cannot load; None once it has."""
    try:
        _encoder()
    except TokenEncoderUnavailable as e:
        return e
    return None


def count_tokens(text: str) -> int:
    """`text`'s cl100k token count, special-token spellings counted as plain text, as the
    OpenAI embeddings API counts them. TokenEncoderUnavailable when the encoding does not
    load."""
    return len(_encoder().encode_ordinary(text))


@lru_cache(maxsize=1)
def _token_chars() -> list[int]:
    """For each cl100k token id, how many characters start in its bytes: each byte that is
    not a UTF-8 continuation byte. A character split over two tokens counts in the first,
    which holds its first byte."""
    enc = _encoder()
    chars = [0] * enc.n_vocab
    for token in range(enc.n_vocab):
        with contextlib.suppress(KeyError):  # ids between the ranks and the special tokens
            chars[token] = sum(1 for b in enc.decode_single_token_bytes(token) if b & 0xC0 != 0x80)
    return chars


def token_ends(text: str) -> list[int]:
    """Where each cl100k token of `text` ends, as a character offset: one encoding of the
    text, from which a chunker places its cuts without encoding again. [] where the
    encoding reads two of `text`'s characters as one (a surrogate pair spelled as two code
    points), which leaves no offsets to place by."""
    chars = _token_chars()
    ends = list(itertools.accumulate(map(chars.__getitem__, _encoder().encode_ordinary(text))))
    return ends if ends and ends[-1] == len(text) else []


class Cl100kCount:
    """The count of an embedder that counts its inputs with cl100k, and where each token of
    an input ends (`TokenEnds`), by which a chunker places its windows. The boot and
    `loom doctor` read `embedder.CL100K_PROVIDERS`, which a test holds to these classes."""

    def count_tokens(self, text: str) -> int:
        return count_tokens(text)

    def token_ends(self, text: str) -> list[int]:
        return token_ends(text)


def check_size(
    text: str, limit: int, model: str, *, count: Callable[[str], int] = count_tokens
) -> int:
    """`text`'s tokens by `count`, the count the request budget takes for it; refuses
    `text` past `limit` of them (EmbedderInputTooLarge, counted as
    loom.embed.inputs_refused)."""
    n = count(text)
    if n > limit:
        from server.observability.metrics import record_embed_input_refused

        record_embed_input_refused(model)
        raise EmbedderInputTooLarge(
            f"input is {n} tokens; {model} max is {limit}. "
            "Chunk the text or use a model with a larger context window."
        )
    return n


async def check_sizes(
    texts: Sequence[str], limit: int, model: str, *, count: Callable[[str], int] = count_tokens
) -> list[int]:
    """`check_size` of each of `texts`, on a worker thread: the exact counts of a batch
    would hold the event loop."""
    return await asyncio.to_thread(
        lambda: [check_size(t, limit, model, count=count) for t in texts]
    )


# Who sends an input that is cut to the embedder's limit rather than refused past it.
# "span" is a search's sentence window of a stored chunk, which a chunk stored under another
# embedder or window setting can pass; "catalog" a catalogue index line, bounded in
# characters, not in the embedder's tokens. A document window fits by construction: never cut.
CutPath = Literal["query", "memory", "code", "tracker", "conversation", "span", "catalog"]


def input_token_limit(embedder: object) -> int | None:
    """The most tokens one input to `embedder` may hold, by its own count; None when the
    deployment states none (a compatible endpoint with `embedding_max_input_tokens` 0), or
    for a test double that has no limit."""
    limit = getattr(embedder, "max_input_tokens", None)
    return int(limit) if limit else None


def cut_inputs(embedder: TokenCounter, texts: Sequence[str], *, path: CutPath) -> list[str]:
    """Each text cut to the embedder's limit with the truncation mark, one
    loom.embed.inputs_cut{path} per text cut; unchanged when the embedder states no limit.
    Only what is embedded is cut, never what is stored. It counts on the calling thread:
    an async caller with many inputs uses `documents.fit_inputs`."""
    limit = input_token_limit(embedder)
    if limit is None:
        return list(texts)
    from server.observability.metrics import record_embed_input_cut

    out: list[str] = []
    for text in texts:
        fitted, cut = fit_text(text, embedder, limit)
        if cut:
            record_embed_input_cut(path)
        out.append(fitted)
    return out


def fit_query(embedder: TokenCounter, text: str) -> str:
    """A query as it is embedded: cut to the embedder's limit, counted on path "query". A
    query is cut, never refused, so a long one still searches by its head."""
    return cut_inputs(embedder, [text], path="query")[0]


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
# httpx's HTTPStatusError carries only "Client error '400 Bad Request' for
# url ..." — the provider's "maximum context length" body never reaches the
# message. An embeddings endpoint's 400 is, in practice, a length rejection
# (the model name and key are fixed per process), so `embed_shrinking` treats it
# as one: a genuinely different 400 shrinks a few times and then raises unchanged.
# A refusal costs more than a shorter retry, so `length_refusal` also needs the
# provider's own words, and excludes a refused key (Gemini answers one with a 400).
_TOO_LONG_MARKERS = (*_LENGTH_WORDS, "400 bad request")


def looks_too_long(exc: BaseException) -> bool:
    # A rate limit or an overload is retried, never shrunk: OpenAI's tokens-per-minute
    # 429 names `type=tokens`, and a shorter text would succeed on the next call.
    if isinstance(exc, ProviderUnavailableError) or _retry.is_retryable(exc):
        return False
    msg = str(exc).lower()
    return any(m in msg for m in _TOO_LONG_MARKERS)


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
    from server.observability.genai import cache_org

    results: list[list[float] | None] = [None] * len(texts)
    misses: list[tuple[int, str]] = []
    hits: list[str] = []
    org = cache_org()
    if not org or not model:  # no org to scope by, private work or a canary: nothing shared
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
    from server.observability.genai import cache_org

    results[index] = vec
    if model and (org := cache_org()):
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
