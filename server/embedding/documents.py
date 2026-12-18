"""Document embeddings for writes, including single-item and recovery paths, and the
explicit cut of an input that is not a document window to its embedder's limit."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from server.core.token_counter import TRUNCATION_MARK, fit_text
from server.embedding._provider import MalformedEmbedding, looks_too_long, vector
from server.embedding.embedder import input_token_limit
from server.observability.metrics import record_embed_input_cut

if TYPE_CHECKING:
    from server.embedding.embedder import Embedder

# Who sends an input that is cut to the embedder's limit rather than refused past it.
# "knowledge" is a document window, sized in characters rather than the embedder's tokens.
CutPath = Literal["query", "memory", "code", "tracker", "conversation", "knowledge"]


def fit_inputs(embedder: Embedder, texts: Sequence[str], *, path: CutPath) -> list[str]:
    """Each text cut to the embedder's limit with TRUNCATION_MARK, one
    loom.embed.inputs_cut{path} per text cut. An embedder that states no limit leaves
    them unchanged. Only what is embedded is cut, never what is stored."""
    limit = input_token_limit(embedder)
    if limit is None:
        return list(texts)
    out: list[str] = []
    for text in texts:
        fitted, cut = fit_text(text, embedder, limit)
        if cut:
            record_embed_input_cut(path)
        out.append(fitted)
    return out


async def document_vectors(
    embedder: Embedder, texts: list[str], *, path: CutPath
) -> list[list[float]]:
    """Embed raw document text, each cut to the embedder's limit, with one validated
    vector per input."""
    values = await embedder.embed_many(fit_inputs(embedder, texts, path=path))
    if len(values) != len(texts):
        raise MalformedEmbedding(
            f"provider returned {len(values)} document vectors for {len(texts)} inputs"
        )
    return [vector(value, embedder.dim) for value in values]


async def document_vector(embedder: Embedder, text: str, *, path: CutPath) -> list[float]:
    """A single stored document uses the same provider purpose as a batch."""
    return (await document_vectors(embedder, [text], path=path))[0]


async def embed_shrinking(
    embedder: Any, text: str, *, path: CutPath, attempts: int = 5
) -> list[float]:
    """One stored vector for `text` (`embed_many`: the raw text, as ingest
    stores it; `embed` is the query path and normalises), halving the input on
    a provider "too long" rejection, each halving counted as a cut of `path`.
    Provider-driven on purpose: the local token counter degrades to
    len//4 without tiktoken and undercounts hex-heavy SQL threefold, so only
    the provider knows the true length. The first try is the text cut to the
    embedder's own limit (`fit_inputs`). Non-length errors propagate at once."""
    text = fit_inputs(embedder, [text], path=path)[0]
    last: BaseException | None = None
    for _ in range(attempts):
        try:
            vecs: list[list[float]] = await embedder.embed_many([text])
            if len(vecs) != 1:
                raise RuntimeError(f"embed_many returned {len(vecs)} vectors for 1 input")
            return vecs[0]
        except Exception as e:
            from server.clients._http_errors import refused_credentials

            if refused_credentials(e) or not looks_too_long(e) or len(text) <= 256:
                raise
            last = e
            text = text[: max(256, len(text) // 2)] + TRUNCATION_MARK
            record_embed_input_cut(path)
    assert last is not None
    raise last
