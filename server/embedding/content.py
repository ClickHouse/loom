"""The content namespaces' embedder under the Postgres authority
(docs/architecture/content-shards.md#vectors-of-record): the served embedder's vectors cut
to the prefix a content model names, 1,024 dims by default, while memories keep the served
width. With `content_embedding_provider` `compatible`, the endpoint's model embeds at its
native 1,024 dims through the client of any compatible endpoint, with the same per-org
cache (docs/architecture/content-shards.md#the-content-embedder).

The model is the namespace's, never the configured one: a query embeds with its serving
model (`model_switch.serving_model`), a chunk with each model it is queued under, so a
namespace switching models keeps its searches during the switch. Every model is a prefix
of the served model or the endpoint's model (`settings.content_model_refusal`): a boot
refuses a namespace that serves another one. A search over memories and documents embeds
its query for both (`query_vectors`): with a prefix, one embed whose full vector reads
memories and whose prefix reads documents; with the endpoint, one embed for each, sent at
once.
"""

from __future__ import annotations

import asyncio

from server.core.errors import ProviderUnavailableError
from server.core.provider_keys import content_embedding_key
from server.core.vectors.prefix import CONTENT_DIMS
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.embedder import get_embedder
from server.embedding.prefix import PrefixEmbedder
from server.settings import settings


def content_embedder(model: str) -> PrefixEmbedder | CompatibleEmbedder:
    """The embedder of a content namespace's chunks or queries under `model`: the endpoint
    when `model` is its model under `content_embedding_provider` compatible, else the
    served embedder cut to `model`, a prefix label of the served model. ValueError for a
    label of another model or wider than it, for content settings `settings.content_model`
    refuses, or for an endpoint URL that is not an HTTP(S) root without credentials."""
    if settings.content_embedding_provider == "compatible" and model == settings.content_model():
        return CompatibleEmbedder(
            model=model,
            dim=CONTENT_DIMS,
            base_url=settings.content_embedding_base_url,
            api_key=content_embedding_key(),
            max_input_tokens=settings.content_embedding_max_input_tokens or None,
        )
    return PrefixEmbedder(base=get_embedder(), spec=model)


async def _documents_vector(embedder: CompatibleEmbedder, text: str) -> list[float] | None:
    """The endpoint's vector of `text`, or None while the endpoint is unavailable."""
    try:
        return await embedder.embed(text)
    except ProviderUnavailableError:
        return None


async def query_vectors(text: str, model: str) -> tuple[list[float], list[float] | None]:
    """A query's vector for memories and its vector for documents whose namespace serves
    `model`. With a prefix, one embed by the served embedder and its prefix at `model`'s
    width, renormalised. With the endpoint, the served embedder's and the endpoint's embeds
    at once: each provider client counts its wait as provider time
    (`request_work.provider_wait`), overlapping waits once. The documents vector is None
    while the endpoint is unavailable, so only the documents' vector leg is lost; a failed
    memories embed raises and stops the endpoint's call."""
    embedder = content_embedder(model)
    if isinstance(embedder, PrefixEmbedder):
        full = await embedder.base.embed(text)
        return full, embedder.project(full)
    documents = asyncio.create_task(_documents_vector(embedder, text))
    try:
        memories = await get_embedder().embed(text)
    except BaseException:
        documents.cancel()
        # Wait for it to stop, so it sends no retry after this call has failed.
        await asyncio.gather(documents, return_exceptions=True)
        raise
    return memories, await documents
