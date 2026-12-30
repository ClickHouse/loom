"""Verifying an org's embedding route before it serves (`org.set_embedding_endpoint`,
docs/architecture/embedding-routes.md).

Short and long canaries go on the query path (`embed`) and the document path
(`embed_many`); each vector from the endpoint must reach `embedding_route_min_cosine`
against the deployment's, which each process keeps by space. Only then, unless a recheck
finds the route already serving the space, a batch of `route_inputs(dim)` long canaries
goes too, in the requests a routed call cuts it into (`routed.send`). A long canary
changes subject about halfway to the deployment's input limit, so the deployment's cut
keeps both subjects and an endpoint that embeds less of it answers a vector of the first
subject alone. A space whose embedder embeds queries alone (a content model switch's
previous model) is verified on the query path alone.

`verify_spaces` verifies a route for each space its role serves now (`spaces_to_verify`):
the save and the recheck worker share it.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from server.clients.embedding_route import RouteFailure, route_inputs
from server.core import pg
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

# (space, canary version, document path) -> the deployment's vectors of each canary, by path.
_references: dict[tuple[str, int, bool], dict[str, list[float]]] = {}


def _repeated(embedder: Embedder, sentence: str, tokens: int) -> str:
    """`sentence` repeated past `tokens` of `embedder`'s count."""
    return sentence * (tokens // max(1, embedder.count_tokens(sentence)) + 1)


def _long(embedder: Embedder, limit: int) -> str:
    """A text past `limit` tokens whose subject changes about `limit / 2` tokens in."""
    return _repeated(embedder, _FIRST, limit // 2) + _repeated(embedder, _SECOND, limit)


async def _canaries(embedder: Embedder) -> tuple[str, str]:
    """The long query canary (`embed` cuts it) and the long document canary, cut to the
    deployment's limit as the document path cuts it."""
    limit = embedder.max_input_tokens or 512
    raw = _long(embedder, limit)
    (document,) = await fit_inputs(embedder, [raw], path="memory")
    return raw, document


async def _vectors(
    embedder: Embedder, query_long: str, document_long: str, *, documents: bool
) -> dict[str, list[float]]:
    found = {
        "query_short": await embedder.embed(_SHORT),
        "query_long": await embedder.embed(query_long),
    }
    if documents:
        short, long = await embedder.embed_many(
            await fit_inputs(embedder, [_SHORT, document_long], path="memory")
        )
        found |= {"document_short": short, "document_long": long}
    return found


async def _deployment_vectors(
    embedder: Embedder, space: str, query_long: str, document_long: str, *, documents: bool
) -> dict[str, list[float]]:
    key = (space, CANARY_VERSION, documents)
    if key not in _references:
        with embedding_route.deployment_own(), customer.system():
            _references[key] = await _vectors(
                embedder, query_long, document_long, documents=documents
            )
    return _references[key]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


async def verify(
    route: Route, embedder: Embedder, space: str, *, documents: bool = True, full: bool = True
) -> str:
    """Why the endpoint of `route` fails verification for `embedder`'s space `space`; ''
    when it passes. `documents`: the document path is verified too, and with `full` a full
    batch of long canaries once every canary passed. The words are Loom's own: a status,
    a kind, a canary's cosine, never the endpoint's text. A busy `RouteFailure` (the
    endpoint asked to wait, or this process had no room for the call) is raised: it says
    nothing about the endpoint's vectors."""
    query_long, document_long = await _canaries(embedder)
    expected = await _deployment_vectors(
        embedder, space, query_long, document_long, documents=documents
    )
    try:
        with customer.for_org(route.org), embedding_route.verifying(route):
            got = await _vectors(embedder, query_long, document_long, documents=documents)
            if (why := _canary_failure(got, expected)) or not (documents and full):
                return why
            sent = [document_long] * route_inputs(embedder.dim)
            vectors = await embedder.embed_many(await fit_inputs(embedder, sent, path="memory"))
    except RouteFailure as failure:
        if failure.busy:
            raise
        return f"the endpoint {failure.why}"
    least = settings.embedding_route_min_cosine
    for vec in vectors:
        if (cosine := _cosine(vec, expected["document_long"])) < least:
            return (
                f"a batch of {len(sent)} long canaries reached cosine {cosine:.3f} (below {least})"
            )
    return ""


def _canary_failure(got: dict[str, list[float]], expected: dict[str, list[float]]) -> str:
    """Why a canary's vector in `got` stays below `embedding_route_min_cosine` against the
    deployment's in `expected`; '' when none does."""
    least = settings.embedding_route_min_cosine
    for name, vec in got.items():
        if (cosine := _cosine(vec, expected[name])) < least:
            path, size = name.split("_")
            return f"the {path} path's {size} canary reached cosine {cosine:.3f} (below {least})"
    return ""


@dataclass(frozen=True)
class Space:
    """An embedding space a route of a role must serve now: its fingerprint, the model
    label its rows are stored under, the deployment embedder it stands in for, whether
    the route must serve it for the route to be stored (`required`), and whether its
    embedder embeds documents."""

    space: str
    label: str
    embedder: Embedder
    required: bool
    documents: bool = True


def content_endpoint() -> bool:
    """Whether the content namespaces embed at their own endpoint, which an org's
    `content` route stands in for: under the Postgres authority, with
    LOOM_CONTENT_EMBEDDING_PROVIDER=compatible."""
    return pg.enabled() and settings.content_embedding_provider == "compatible"


async def spaces_to_verify(role: str) -> list[Space]:
    """The spaces a route of `role` serves now. `served`: the deployment's current space,
    then a queued model change's target. `content`: the content endpoint's model, then a
    content model switch's previous model, whose endpoint embeds queries alone; ValueError
    while no content endpoint is configured (`content_endpoint`)."""
    if role == "content":
        from server.embedding import content

        if not content_endpoint():
            raise ValueError("no content embedding endpoint is configured")

        model = settings.content_model()
        found = [
            Space(
                content.content_space(model, settings.content_embedding_base_url),
                model,
                content.content_embedder(model),
                required=True,
            )
        ]
        if previous := settings.content_previous_model():
            url = settings.content_embedding_previous_base_url
            found.append(
                Space(
                    content.content_space(previous, url),
                    previous,
                    content.query_embedder(previous),
                    required=False,
                    documents=False,
                )
            )
        return found
    from server.embedding.embedder import get_embedder, served_model_label, served_space
    from server.insights.app.provider_coordinator import queued_target

    current = served_space()
    found = [Space(current, served_model_label(settings.embedding_model), get_embedder(), True)]
    queued = await queued_target()
    if queued is not None and queued[0] != current:
        # A rebuild's target embeds as the served embedder does; its type names its count.
        target = cast(Embedder, queued[2])
        found.append(Space(queued[0], queued[1], target, required=False))
    return found


async def verify_spaces(
    route: Route, wanted: list[Space] | None = None, *, recheck: bool = False
) -> tuple[list[dict[str, Any]], str]:
    """The spaces `route` passed verification for, of those its role serves now (or
    `wanted`), as its row stores them, and why it failed a space it must serve ('' when it
    passed every one of those); a space it need not serve that fails is left out. A
    `recheck` sends no full batch of long canaries for a space the route serves already:
    its endpoint passed one when it was saved or first verified for the space."""
    passed: list[dict[str, Any]] = []
    for want in wanted if wanted is not None else await spaces_to_verify(route.role):
        full = not (recheck and want.space in route.spaces)
        why = await verify(route, want.embedder, want.space, documents=want.documents, full=full)
        if why:
            if want.required:
                return passed, f"{want.label}: {why}"
            continue
        passed.append(
            {
                "space": want.space,
                "model": want.label,
                "dims": want.embedder.dim,
                "verified_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
            }
        )
    return passed, ""
