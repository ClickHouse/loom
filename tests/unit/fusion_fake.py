"""The fusion of a document search with its settings at their defaults, for the tests
of its legs: every leg weighs 1 and k is 60."""

from __future__ import annotations

from types import MappingProxyType
from typing import cast

from server.knowledge.app.search import ChunkHit, fuse_rrf
from server.knowledge.app.search_legs import Fusion
from server.knowledge.store.source_candidates import Leg
from server.settings.catalog import FUSION_LEGS

DEFAULT_WEIGHTS = MappingProxyType(dict.fromkeys(FUSION_LEGS, 1.0))
DEFAULT_FUSION = Fusion(DEFAULT_WEIGHTS, 60.0)


def fuse(*, top_k: int, **pools: list[ChunkHit]) -> list[ChunkHit]:
    """`fuse_rrf` of the pools named by leg, at the default fusion."""
    legs = cast("dict[Leg, list[ChunkHit]]", pools)
    return fuse_rrf(legs, top_k=top_k, weights=DEFAULT_WEIGHTS, k=DEFAULT_FUSION.k)
