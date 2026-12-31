"""org.set_embedding_endpoint / org.embedding_endpoint handlers, and the platform admin's
`/v1/admin/embedding_endpoint.set` (docs/architecture/embedding-routes.md).

An org admin sets the route on a token its principal uses itself (`authz.org_reach`), and
a save is verified against the deployment's vectors before it is stored. A platform admin
admits the route's host for the org, holds or releases the route, or clears it; it never
sets a URL, and reads none past its host, nor a key.
"""

from __future__ import annotations

import ipaddress
import json
import math
from datetime import UTC, datetime
from typing import Any, cast

from server.clients.embedding_route import RouteFailure
from server.core import embedding_routes, secrets_at_rest
from server.core.errors import (
    AuthInsufficientError,
    GatewayRequiredError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.identity.api.models_embedding_endpoint import (
    EmbeddingEndpointAdminInput,
    EmbeddingEndpointAdminOutput,
    OrgEmbeddingEndpointInput,
    OrgEmbeddingEndpointOutput,
    OrgSetEmbeddingEndpointInput,
    RouteState,
    VerifiedSpace,
)
from server.identity.app.embedding_route_verify import content_endpoint
from server.identity.app.org_admin import caller, one_org
from server.llm import embedding_route
from server.settings import settings
from server.settings.catalog import url_host

# The private address ranges an admission may name: RFC 1918 and unique local space.
_PRIVATE = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def _require_reach(org: str) -> None:
    """Refuse a caller that is not an org admin of `org` on a token its principal uses
    itself: a scoped, delegated or impersonated token, or a third-party client's session,
    keeps org_admin for the org's other ops, but a route sends the org's content where its
    setter picks. With auth off there is no caller to check."""
    from server.auth import authz
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None and not settings.auth_actually_required():
        return
    if auth is None or not authz.org_reach(auth, org):
        raise AuthInsufficientError(
            f"the embedding route of org {quoted_name(org)} is set and read only by an org "
            "admin of it signed in itself"
        )


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _deployment_refusal(role: str) -> str:
    """Why the embedder a route of `role` would stand in for takes none; '' when it
    does."""
    from server.embedding.embedder import provider_for

    if settings.gateway_required():
        return ""  # refused as GatewayRequiredError
    if role == "content":
        if not content_endpoint():
            return (
                "the content namespaces embed with the deployment's embedder, which the "
                "org's served route stands in for (a content route needs "
                "LOOM_CONTENT_EMBEDDING_PROVIDER=compatible under the Postgres authority)"
            )
        try:
            settings.content_model()
        except ValueError as e:  # a boot with no content namespaces allows this
            return str(e)
        if not settings.content_embedding_max_input_tokens:
            return (
                "the content endpoint states no input limit "
                "(LOOM_CONTENT_EMBEDDING_MAX_INPUT_TOKENS is 0), so no canary can cover what "
                "it sends"
            )
        return ""
    provider = provider_for(settings.embedding_model)
    if provider in ("bedrock", "gemini"):
        return (
            f"the deployment embeds with {provider}, whose wire is not the OpenAI-compatible "
            "one a route speaks"
        )
    if provider == "compatible" and not settings.embedding_max_input_tokens:
        return (
            "the deployment's compatible embedder states no input limit "
            "(LOOM_EMBEDDING_MAX_INPUT_TOKENS is 0), so no canary can cover what it sends"
        )
    return ""


def _url_refusal(base_url: str, row: dict[str, Any]) -> str:
    """Why `base_url` may not be the route's root; '' when it may. https at one host
    spelling, no credentials, query or fragment; plain http only to a host a platform
    admin admitted for the org within loopback ranges alone, under
    embedding_route_allow_loopback_http."""
    from server.memory.domain.classify_endpoints import one_host

    refusal, parts, host = one_host(base_url)
    if parts is None:
        return refusal
    if parts.username is not None or parts.password is not None:
        return "it may not carry a user name or password"
    if parts.query or parts.fragment:
        return "it may not carry a query or a fragment"
    if parts.scheme == "https":
        return ""
    ranges = [str(r) for r in row["admitted_ranges"] or ()]
    loopback = bool(ranges) and all(map(_is_loopback, ranges))
    admitted = host == str(row["admitted_host"]) and bool(row["admitted_private"])
    plain = settings.embedding_route_allow_loopback_http and admitted and loopback
    if parts.scheme == "http" and plain:
        return ""
    return "it must be https"


def _is_loopback(spelled: str) -> bool:
    """Whether the range `spelled` is loopback alone, as the transport tells an address:
    inside 127.0.0.0/8, or ::1."""
    return ipaddress.ip_network(spelled, strict=False).is_loopback


def _spaces_out(raw: str) -> list[VerifiedSpace]:
    out = []
    for s in embedding_route.spaces_of(raw):
        at = s.get("verified_at")
        when = datetime.fromisoformat(str(at)) if at else None
        dims = s.get("dims")
        width = dims if isinstance(dims, int) else 0
        out.append(VerifiedSpace(model=str(s.get("model", "")), dims=width, verified_at=when))
    return out


def current_space(role: str) -> str:
    """The space a route of `role` must serve now: the deployment's for `served`, the
    content endpoint's model for `content`; '' when no content endpoint is configured or
    its settings are refused."""
    from server.embedding.embedder import served_space

    if role != "content":
        return served_space()
    if not content_endpoint():
        return ""
    from server.embedding.content import content_space

    try:
        model = settings.content_model()
    except ValueError:  # a boot with no content namespaces allows this; a set says why
        return ""
    return content_space(model, settings.content_embedding_base_url)


def _serves(role: str) -> tuple[str, int]:
    """The model name a route of `role` sends its endpoint and the width it must answer,
    so an org admin can start its server before the first save; ("", 0) while the
    deployment's embedder takes no route."""
    from server.embedding.content import content_embedder
    from server.embedding.embedder import get_embedder, served_refusal
    from server.embedding.routed import Routable

    if settings.gateway_required() or _deployment_refusal(role):
        return "", 0
    if role == "content":
        embedder: object = content_embedder(settings.content_model())
    elif served_refusal() is None:
        embedder = get_embedder()
    else:
        return "", 0
    # Routable: the refusal above leaves out bedrock, gemini and a content model on the
    # served embedder's prefix.
    routed = cast(Routable, embedder)
    return routed.route_model(), routed.dim


def health_rows() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What Health reads of the routes this process last copied, with no read of its own:
    each route that failed verification for the space it must serve, "<org> (<role>)",
    and the orgs whose served route a queued model change's rebuild waits on (fallback
    off, and held or not verified for the change's target)."""
    target = embedding_route.target_space()
    failing: list[str] = []
    waiting: list[str] = []
    for route in embedding_route.routes_in_hand():
        current = current_space(route.role)
        if route.error_stored and current not in route.spaces:
            failing.append(f"{route.org} ({route.role})")
        if (
            target
            and route.role == "served"
            and not route.fallback
            and (route.held or target not in route.spaces)
        ):
            waiting.append(route.org)
    return tuple(sorted(failing)), tuple(sorted(waiting))


def _state(row: dict[str, Any]) -> RouteState:
    if not row["base_url"]:
        return "none"
    if row["held"]:
        return "held"
    if settings.gateway_required():
        return "gateway_required"
    # A save clears the last error: one stored since is a call or a recheck the route
    # failed.
    if row["last_error"]:
        return "failing"
    current = current_space(str(row["role"]))
    spaces = embedding_route.spaces_of(str(row["spaces"]))
    if current and any(s.get("space") == current for s in spaces):
        return "verified"
    return "not_verified"


def _output(row: dict[str, Any]) -> OrgEmbeddingEndpointOutput:
    named = bool(row["base_url"])
    model, dims = _serves(str(row["role"]))
    # A route saved before the setting was lowered runs at the setting: the number shown,
    # and the one a Test sends back, is the one each process sends at.
    concurrency = min(int(row["concurrency"]), settings.embedding_route_max_concurrency)
    return OrgEmbeddingEndpointOutput(
        org=str(row["org"]),
        role=row["role"],
        base_url=str(row["base_url"]),
        has_key=bool(row["key_enc"]),
        fallback_to_deployment=bool(row["fallback"]) and named,
        concurrency=concurrency if named else 0,
        model=model,
        dims=dims,
        spaces=_spaces_out(str(row["spaces"])) if named else [],
        state=_state(row),
        last_error=str(row["last_error"]),
        admitted_host=str(row["admitted_host"]),
        admitted_private=bool(row["admitted_private"]),
        note=embedding_route.EMBEDDING_ONLY,
        generation=int(row["generation"]),
        updated_by=str(row["updated_by"]),
        updated_at=row["updated_at"] if row["updated_by"] else None,
    )


def _admin_output(row: dict[str, Any]) -> EmbeddingEndpointAdminOutput:
    """What a platform admin reads of an org's route: its host, admission and state, never
    the URL past its host, the key, the last error or who saved it."""
    return EmbeddingEndpointAdminOutput(
        org=str(row["org"]),
        role=row["role"],
        host=url_host(str(row["base_url"])) if row["base_url"] else "",
        state=_state(row),
        admitted_host=str(row["admitted_host"]),
        admitted_private=bool(row["admitted_private"]),
        admitted_ranges=[str(r) for r in row["admitted_ranges"] or ()],
    )


async def _current(org: str, role: str) -> dict[str, Any]:
    return await embedding_routes.get(org, role) or embedding_routes.empty(org, role)


def set_audit_subject(input: OrgSetEmbeddingEndpointInput, response: Any) -> dict[str, Any]:
    """What `org.set_embedding_endpoint`'s audit row records: the role, the endpoint's
    host ("" for a clear), the fallback and the concurrency, and whether a key was sent;
    never the key or the URL's path."""
    url = input.base_url.strip()
    return {
        "role": input.role,
        "host": url_host(url) if url else "",
        "fallback_to_deployment": input.fallback_to_deployment,
        "concurrency": input.concurrency,
        "key_sent": input.api_key is not None,
    }


async def handle_org_embedding_endpoint(
    input: OrgEmbeddingEndpointInput,
) -> OrgEmbeddingEndpointOutput:
    """The org's route: its URL, whether a key is set, its verified spaces and state;
    never the key."""
    one_org(input.org)
    _require_reach(input.org)
    return _output(await _current(input.org, input.role))


async def handle_org_set_embedding_endpoint(
    input: OrgSetEmbeddingEndpointInput,
) -> OrgEmbeddingEndpointOutput:
    """Set, replace or clear (an empty `base_url`) the org's route. The endpoint is
    verified for the deployment's embedding space before it is stored, and one that fails
    is refused with nothing changed; a queued model change's target is verified too, and
    the route serves it only when that passes (an endpoint serving one model passes it
    once its server serves the target, saved again). The precondition: a route no longer
    at `expected_generation`, or one whose generation moved while the save verified the
    endpoint (a platform admin's clear, another save, a failed recheck), answers 409
    PRECONDITION_FAILED (`reason: "embedding_route_changed"`) with nothing stored."""
    from server.auth.grant_claims import embedding_route_change
    from server.identity.app.embedding_route_verify import verify_spaces

    org = input.org
    one_org(org)
    _require_reach(org)
    base_url = input.base_url.strip().rstrip("/")
    if not base_url:
        # A clear goes through whatever the deployment's embedder now is: the org's content
        # returns to the deployment's provider.
        async with embedding_route_change(org):
            row = await _current(org, input.role)
            _require_unchanged(org, row, input.expected_generation)
            return await _save(org, input.role, "", "", input, [], row)
    if settings.gateway_required():
        raise GatewayRequiredError(
            f"{settings.gateway_required_by()} sends model calls only to the inference gateway: "
            "an org's embedding route is not used"
        )
    if why := _deployment_refusal(input.role):
        raise ValidationError(
            f"no embedding route can be set: {why}", reason="embedding_route_refused"
        )
    if input.concurrency > settings.embedding_route_max_concurrency:
        raise ValidationError(
            f"concurrency may be at most {settings.embedding_route_max_concurrency} "
            "(embedding_route_max_concurrency)",
            field="concurrency",
        )
    before = await _current(org, input.role)
    _require_unchanged(org, before, input.expected_generation)
    if why := _url_refusal(base_url, before):
        raise ValidationError(f"base_url: {why}", field="base_url")
    candidate = embedding_route.Route(
        org=org,
        base_url=base_url,
        key=_key(input, base_url, before),
        key_lost=False,
        fallback=input.fallback_to_deployment,
        concurrency=input.concurrency,
        spaces=frozenset(),
        generation=int(before["generation"]) + 1,
        held=False,
        admitted_host=str(before["admitted_host"]),
        admitted_private=bool(before["admitted_private"]),
        admitted_ranges=tuple(before["admitted_ranges"]),
        role=input.role,
    )
    try:
        spaces, why = await verify_spaces(candidate)
    except RouteFailure as failure:
        # Busy, a wait the endpoint asked for or no room in this process: no verdict.
        raise OverloadedError(
            f"the endpoint was not verified: the route {failure.why}; nothing was saved, try again",
            reason="embedding_route_busy",
            retry_after_s=max(1, math.ceil(failure.retry_after_s)),
        ) from None
    if why:
        raise ValidationError(
            f"the endpoint failed verification for {why}", reason="embedding_route_unverified"
        )
    async with embedding_route_change(org):
        row = await _current(org, input.role)
        # The verification vouches for the route as `before` held it, and for no URL, key
        # or clear written since.
        _require_unchanged(org, row, int(before["generation"]))
        key = _key(input, base_url, row)
        return await _save(org, input.role, base_url, key, input, spaces, row)


def _require_unchanged(org: str, row: dict[str, Any], generation: int | None) -> None:
    """Refuse (409) a save of a route that is no longer at the `generation` it was read at;
    None: no generation was read."""
    if generation is not None and int(row["generation"]) != generation:
        raise PreconditionFailedError(
            f"the embedding route of org {quoted_name(org)} changed since it was read, so "
            "nothing was saved: read it again",
            reason="embedding_route_changed",
        )


def _key(input: OrgSetEmbeddingEndpointInput, base_url: str, row: dict[str, Any]) -> str:
    """The key a save of `base_url` sends and stores: the one sent, else the key `row`
    stores while the URL stays the same, else none, since a key is never sent to a host it
    was not given for."""
    if input.api_key is not None:
        return input.api_key
    stored = embedding_route.endpoint_public(str(row["base_url"]))
    if embedding_route.endpoint_public(base_url) != stored:
        return ""
    return secrets_at_rest.unseal(embedding_routes.KEY_PURPOSE, str(row["key_enc"]))


async def _save(
    org: str,
    role: str,
    base_url: str,
    key: str,
    input: OrgSetEmbeddingEndpointInput,
    spaces: list[dict[str, Any]],
    before: dict[str, Any],
) -> OrgEmbeddingEndpointOutput:
    """Store the route; the generation moves when its URL, key or verified spaces do."""
    if key:
        secrets_at_rest.require_sealable()
    old_key, lost = secrets_at_rest.unseal_or_lost(
        embedding_routes.KEY_PURPOSE, str(before["key_enc"])
    )
    old_spaces = {s.get("space") for s in embedding_route.spaces_of(str(before["spaces"]))}
    changed = (
        base_url != before["base_url"]
        or lost
        or key != old_key
        or {s["space"] for s in spaces} != old_spaces
    )
    row = {
        **before,
        "base_url": base_url,
        "key_enc": secrets_at_rest.seal(embedding_routes.KEY_PURPOSE, key) if key else "",
        "fallback": int(input.fallback_to_deployment) if base_url else 0,
        "concurrency": input.concurrency if base_url else 0,
        "spaces": json.dumps(spaces),
        "generation": int(before["generation"]) + 1 if changed else int(before["generation"]),
        "last_error": "",
        "updated_by": caller(org),
        "updated_at": _now(),
    }
    await embedding_routes.write(row)
    embedding_route.note_change()
    return _output(row)


def _range_refusal(spelled: str) -> str:
    """Why `spelled` may not be an admitted range; '' when it may."""
    try:
        net = ipaddress.ip_network(spelled.strip(), strict=False)
    except ValueError:
        return f"{spelled!r} is not a CIDR range"
    if _is_loopback(spelled.strip()):
        if settings.embedding_route_allow_loopback_http:
            return ""
        return f"{spelled} is loopback, admitted only under embedding_route_allow_loopback_http"
    if not any(net.version == p.version and net.subnet_of(p) for p in _PRIVATE):  # type: ignore[arg-type]
        return f"{spelled} is not inside an RFC 1918 or unique local range"
    return ""


def _overlaps(a: str, b: str) -> bool:
    x, y = ipaddress.ip_network(a, strict=False), ipaddress.ip_network(b, strict=False)
    return x.version == y.version and x.overlaps(y)


async def admin_set(input: EmbeddingEndpointAdminInput, by: str) -> EmbeddingEndpointAdminOutput:
    """A platform admin's change to an org's route (`EmbeddingEndpointAdminInput.action`).
    An admission of a private host takes ranges no other org's admission overlaps."""
    from server.auth.grant_claims import embedding_route_admissions, embedding_route_change
    from server.settings.catalog import ascii_host, is_bare_host

    org = input.org
    one_org(org)
    if input.action != "admit":
        async with embedding_route_change(org):
            row = await _current(org, input.role)
            if input.action == "clear":
                row |= {"base_url": "", "key_enc": "", "spaces": "[]", "last_error": ""}
                row["generation"] = int(row["generation"]) + 1
            else:
                row["held"] = int(input.action == "hold")
            row["platform_by"] = by
            await embedding_routes.write(row)
        embedding_route.note_change()
        return _admin_output(row)
    try:
        host = ascii_host(input.host)
    except ValueError:
        host = ""
    if not host or not is_bare_host(host):
        raise ValidationError("host must be one host name or address", field="host")
    ranges = [r.strip() for r in input.ranges]
    if input.private and not ranges:
        raise ValidationError("a private host's admission names its address ranges", field="ranges")
    if not input.private and ranges:
        raise ValidationError(
            "only a private host's admission names address ranges", field="ranges"
        )
    for spelled in ranges:
        if why := _range_refusal(spelled):
            raise ValidationError(why, field="ranges")
    async with embedding_route_admissions():
        for other in await embedding_routes.all_rows():
            if other["org"] == org:
                continue
            for theirs in other["admitted_ranges"] or ():
                if any(_overlaps(mine, str(theirs)) for mine in ranges):
                    raise ValidationError(
                        "a range overlaps one admitted for another org", field="ranges"
                    )
        async with embedding_route_change(org):
            row = await _current(org, input.role)
            row |= {
                "admitted_host": host,
                "admitted_private": int(input.private),
                "admitted_ranges": ranges,
                "platform_by": by,
            }
            await embedding_routes.write(row)
    embedding_route.note_change()
    return _admin_output(row)
