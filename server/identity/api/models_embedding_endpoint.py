"""org.set_embedding_endpoint / org.embedding_endpoint — wire models.

An org admin routes the embedding calls of the org's standard namespaces to the org's own
OpenAI-compatible endpoint, which serves the deployment's embedding model: an org's GPU
host, or the deployment's hosted model on the org's own key. Loom verifies the endpoint
against the deployment's vectors before it uses it, and with `fallback_to_deployment` off
never sends that stored content to the deployment's embedding provider. Only embedding
calls move: the deployment's language model still reads the content and the queries
(docs/architecture/embedding-routes.md).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.operations.arguments import PerItemInput
from server.operations.base import CREDENTIAL

# The embedder a route stands in for: "served", the deployment's embedder; "content", the
# content namespaces' own endpoint under the Postgres authority
# (LOOM_CONTENT_EMBEDDING_PROVIDER=compatible).
RouteRole = Literal["served", "content"]
# What a route does now: verified for the deployment's current embedding space, not
# verified for it, failing (verified, but a call to it failed since it was saved and it has
# not answered since), held by a platform admin, or unused while the deployment requires
# its inference gateway; "none" when no URL is set.
RouteState = Literal["none", "verified", "not_verified", "failing", "held", "gateway_required"]


class OrgSetEmbeddingEndpointInput(PerItemInput, AudienceInput):
    org: str
    # Which route: "served" embeds for the deployment's embedding model, "content" for the
    # content embedding model under the Postgres authority.
    role: RouteRole = "served"
    # The endpoint's API root (https, one host, no credentials, query or fragment), whose
    # `/embeddings` answers the OpenAI embeddings request; "" clears the route.
    base_url: str = Field(default="", max_length=2048)
    # The endpoint's key, sent as a bearer token; sealed at rest and never returned. Left
    # out, the stored key is kept while the URL stays the same; "" sends none.
    api_key: str | None = Field(default=None, max_length=4096, json_schema_extra=CREDENTIAL)
    # True lets a call the route does not serve go to the deployment's embedding provider;
    # false (the default) holds it instead, so the org's stored text never goes there.
    fallback_to_deployment: bool = False
    # Calls at once one Loom process sends the endpoint, 1 to the deployment's
    # embedding_route_max_concurrency.
    concurrency: int = Field(default=4, ge=1, le=256)
    # The route's `generation` as `org.embedding_endpoint` read it: the save answers 409
    # PRECONDITION_FAILED with nothing stored when the route changed since. Left out, only a
    # change made while the save verifies the endpoint refuses it.
    expected_generation: int | None = Field(default=None, ge=0)


class OrgEmbeddingEndpointInput(PerItemInput, AudienceInput):
    org: str
    # Which route: "served" or "content", as `org.set_embedding_endpoint` takes it.
    role: RouteRole = "served"


class VerifiedSpace(ClosedModel):
    """An embedding space the endpoint passed verification for."""

    # The deployment's model label the space stores rows under.
    model: str
    dims: int
    verified_at: datetime | None = None


class OrgEmbeddingEndpointOutput(AudienceEcho):
    org: str
    role: RouteRole = "served"
    # The path can carry text the org admin chose, beyond the admitted host.
    base_url: Annotated[str, CONTENT] = ""
    # Whether a key is stored; the key itself is never returned.
    has_key: bool = False
    fallback_to_deployment: bool = False
    # Calls at once one Loom process sends the endpoint: the saved number, or the
    # deployment's embedding_route_max_concurrency when that is lower.
    concurrency: int = 0
    # The model name the endpoint is sent and must answer as, for the deployment's current
    # embedding space; "" while the deployment's embedder takes no route.
    model: str = ""
    # The width of the vectors the endpoint must return; 0 while no route can be set.
    dims: int = 0
    # The embedding spaces the endpoint passed verification for.
    spaces: list[VerifiedSpace] = Field(default_factory=list)
    state: RouteState = "none"
    # The last failure in Loom's own words (a status, a kind, a canary's cosine), never
    # the endpoint's text; "" when none.
    last_error: str = ""
    # The host a platform admin admitted for this org's route, "" for none; whether it is
    # a private host reached only inside its admitted address ranges.
    admitted_host: str = ""
    admitted_private: bool = False
    # What the route moves: embedding calls only.
    note: str = ""
    # Moves when the route's URL, key or verified spaces change, when it is cleared and when
    # a recheck stores a new failure: a save sends it back as `expected_generation`.
    generation: int = 0
    # The org admin who last set or cleared the route, and when; a call's failure, a recheck
    # and a platform admin's change move neither.
    updated_by: str = ""
    updated_at: datetime | None = None


class EmbeddingEndpointAdminOutput(ClosedModel):
    """What `/v1/admin/embedding_endpoint.set` answers a platform admin: the route's host,
    admission and state, never its URL past the host, its key or its last error."""

    org: str
    role: RouteRole = "served"
    # The host of the route's URL; "" when no route is set.
    host: str = ""
    state: RouteState = "none"
    admitted_host: str = ""
    admitted_private: bool = False
    admitted_ranges: list[str] = Field(default_factory=list)


class EmbeddingEndpointAdminInput(ClosedModel):
    """`/v1/admin/embedding_endpoint.set`: a platform admin admits a host for an org's
    route, holds the route or lifts its hold, or clears it. Never sets a URL."""

    org: str
    role: RouteRole = "served"
    # admit: let the org's route reach `host` (with `private`, only at addresses inside
    # `ranges`); hold: the route serves nothing until released; release: lift the hold;
    # clear: drop the route's URL and key, so its calls go to the deployment's provider.
    action: Literal["admit", "hold", "release", "clear"]
    host: str = Field(default="", max_length=253)
    # The host resolves to private addresses: reached only inside `ranges`.
    private: bool = False
    # CIDRs inside RFC 1918 or unique local space (127.0.0.0/8 only under
    # embedding_route_allow_loopback_http) the private host may resolve to.
    ranges: list[str] = Field(default_factory=list, max_length=16)
    # A note on why, kept in the audit row; at most 500 characters.
    reason: str = Field(default="", max_length=500)
