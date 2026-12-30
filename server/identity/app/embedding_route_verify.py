"""Verifying an org's embedding route before it serves (`org.set_embedding_endpoint`).

Fixed canary texts are embedded by the deployment's embedder for its space and by the
org's endpoint through the route's own transport, each on the query path (`embed`, which
cuts the text and, for a local model, adds its query prefix) and on the document path
(`embed_many`). Each path has a short canary and a long one: a fixed text longer than the
deployment's input limit, cut by the deployment's own cut for that path, so it reaches the
limit, its second half on another subject than its first. An endpoint whose maximum
sequence length is below the deployment's then refuses it or truncates it to a vector far
from the deployment's. The document path also sends a full request of long canaries, the
most inputs and tokens one of the route's requests carries, which an endpoint whose batch
bound is lower refuses. The route passes when the endpoint answers as the model sent, at
the width expected, and every canary vector reaches `embedding_route_min_cosine` against
the deployment's.

The deployment's vectors are kept per process by space: a handful of calls per process
and space, and no table.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from server.clients.embedding_route import RouteFailure, route_inputs
from server.embedding.documents import fit_inputs
from server.embedding.embedder import Embedder
from server.llm import customer, embedding_route
from server.llm.embedding_route import Route
from server.settings import settings

# Bump when a canary text changes: the references kept under the old ones are dropped.
CANARY_VERSION = 1
_SHORT = "Quarterly revenue grew while support tickets about billing fell."
_FIRST = (
    "The river delta floods each spring, carrying silt across the rice terraces, and the "
    "farmers open the sluice gates at dawn so the water settles evenly over the fields. "
)
_SECOND = (
    "A compiler lowers the parsed syntax tree into an intermediate form, allocates "
    "registers for each live value, and emits machine code for the target processor. "
)

# (space, canary version) -> the deployment's vectors of each canary, by path.
_references: dict[tuple[str, int], dict[str, list[float]]] = {}


def _long(limit: int) -> str:
    """A text past `limit` tokens by a wide margin, its second half on another subject."""
    half = max(1, (limit * 6) // len(_FIRST) + 1)
    return _FIRST * half + _SECOND * half


async def _canaries(embedder: Embedder) -> tuple[str, str]:
    """The long query canary (`embed` cuts it) and the long document canary, cut to the
    deployment's limit as the document path cuts it."""
    limit = embedder.max_input_tokens or 512
    raw = _long(limit)
    (document,) = await fit_inputs(embedder, [raw], path="memory")
    return raw, document


async def _vectors(
    embedder: Embedder, query_long: str, document_long: str
) -> dict[str, list[float]]:
    return {
        "query_short": await embedder.embed(_SHORT),
        "query_long": await embedder.embed(query_long),
        **dict(
            zip(
                ("document_short", "document_long"),
                await embedder.embed_many(
                    await fit_inputs(embedder, [_SHORT, document_long], path="memory")
                ),
                strict=True,
            )
        ),
    }


async def _deployment_vectors(
    embedder: Embedder, space: str, query_long: str, document_long: str
) -> dict[str, list[float]]:
    key = (space, CANARY_VERSION)
    if key not in _references:
        with embedding_route.deployment_own(), customer.system():
            _references[key] = await _vectors(embedder, query_long, document_long)
    return _references[key]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


async def verify(route: Route, embedder: Embedder, space: str) -> str:
    """Why the endpoint of `route` fails verification for `embedder`'s space `space`; ''
    when it passes. The words are Loom's own: a status, a kind, a canary's cosine, never
    the endpoint's text."""
    query_long, document_long = await _canaries(embedder)
    expected = await _deployment_vectors(embedder, space, query_long, document_long)
    full = [document_long] * route_inputs(embedder.dim)
    try:
        with customer.for_org(route.org), embedding_route.verifying(route):
            got = await _vectors(embedder, query_long, document_long)
            batch = await embedder.embed_many(await fit_inputs(embedder, full, path="memory"))
    except RouteFailure as failure:
        return f"the endpoint {failure.why}"
    least = settings.embedding_route_min_cosine
    for name, vec in got.items():
        if (cosine := _cosine(vec, expected[name])) < least:
            path, size = name.split("_")
            return f"the {path} path's {size} canary reached cosine {cosine:.3f} (below {least})"
    for vec in batch:
        if (cosine := _cosine(vec, expected["document_long"])) < least:
            return (
                f"a full request of {len(full)} long canaries reached cosine {cosine:.3f} "
                f"(below {least})"
            )
    return ""
