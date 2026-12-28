"""The content namespaces' embedder under the Postgres authority
(docs/architecture/content-shards.md#vectors-of-record): the served embedder's vectors cut
to the prefix a content model names, 1,024 dims by default, while memories keep the served
width.

The model is the namespace's, never the configured one: a query embeds with its serving
model (`model_switch.serving_model`), a chunk with each model it is queued under, so a
namespace switching between widths keeps its searches during the switch. Every model is a
prefix of the served model (`settings.content_model_refusal`): a boot refuses a namespace
that serves another one. A search over memories and documents embeds its query once
(`query_vectors`): the full vector reads memories, its renormalised prefix reads documents.
"""

from __future__ import annotations

from server.embedding.embedder import get_embedder
from server.embedding.prefix import PrefixEmbedder


def content_embedder(model: str) -> PrefixEmbedder:
    """The embedder of a content namespace's chunks or queries under `model`, a prefix
    label of the served model. ValueError for a label of another model, or one wider than
    it."""
    return PrefixEmbedder(base=get_embedder(), spec=model)


async def query_vectors(text: str, model: str) -> tuple[list[float], list[float]]:
    """A query's vector for memories and its vector for documents whose namespace serves
    `model`: one embed by the served embedder, and its prefix at `model`'s width,
    renormalised."""
    embedder = content_embedder(model)
    full = await embedder.base.embed(text)
    return full, embedder.project(full)
