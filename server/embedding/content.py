"""The content namespaces' embedder under the Postgres authority (design §2.3): the served
embedder's vectors cut to the content model's prefix (`settings.content_model()`), so a
content vector of record is 1,024 dims by default while memories keep the served width.

A search over memories and documents embeds its query once (`query_vectors`): the full
vector reads memories, its renormalised prefix reads documents.
"""

from __future__ import annotations

from server.embedding.embedder import get_embedder
from server.embedding.prefix import PrefixEmbedder
from server.settings import settings


def content_embedder() -> PrefixEmbedder:
    """The embedder of content namespaces' chunks and queries: the served embedder cut to
    the content model's prefix. ValueError when `content_embedding_model` names no prefix
    of the served model, or one wider than it."""
    return PrefixEmbedder(base=get_embedder(), spec=settings.content_model())


async def query_vectors(text: str) -> tuple[list[float], list[float]]:
    """A query's vector for memories and its vector for documents: one embed by the served
    embedder, and its prefix at the content model's width, renormalised."""
    embedder = content_embedder()
    full = await embedder.base.embed(text)
    return full, embedder.project(full)
