"""Whether a model call may carry restricted content to its endpoint.

A plain-HTTP endpoint lets anyone on the path read what is sent, and a keyless one
answers whoever reaches it. A call for a restricted scope goes to such an endpoint only
when its host is loopback (`localhost`, a `.localhost` name, a loopback address, never
resolved) or `model_endpoint_insecure_allowed` lists it with a reason; otherwise the
model client refuses it before a byte leaves (`check_request`, run by
`server.clients._http._on_request` on every request and every redirect hop).

The scope is the call's attribution (`customer.attribution`): a mirror namespace, or a
namespace the directory restricts; for a call naming its org and no namespace, an org
that holds any restricted namespace. A directory that cannot be read counts as
restricted. A request is judged by its own namespace: a search across namespaces embeds
the caller's query, which is the caller's text, not content of the namespaces it reads.
A call naming no org (the deployment's own: the startup probe, the recalibration pairs)
carries no tenant content; one made under `customer.system` inside a request for an org
(a corpus calibration) is judged by that org, as `customer.require` judges the switch.

A refused call raises `ModelEndpointInsecure`, a `ModelCallRefused`: a request answers
503 MODEL_ENDPOINT_INSECURE, a background job leaves the scope's work for `HOLD_S` with
no attempt spent, and a reranker or classifier keeps its input order or the caller's
type. Each host's posture as last called is kept for the `model_endpoint_insecure`
Health problem (`observed`).
"""

from __future__ import annotations

import ipaddress
import logging
import time
from collections.abc import Mapping
from typing import Literal

import httpx

from server.auth.directory import ClassificationUnavailable, directory
from server.clients._http import KEY_HEADERS
from server.core import naming
from server.core.errors import ModelEndpointInsecure
from server.llm import customer
from server.settings import settings
from server.settings.catalog import parse_insecure_allowed, url_host

log = logging.getLogger(__name__)

Posture = Literal["ok", "plain_http", "keyless"]
HOLD_REASON = "model_endpoint_insecure"
# not a setting: how long a job leaves a scope's calls; a setting change ends no hold sooner
HOLD_S = 300.0
# not a setting: how often one host and scope's refusal is logged again
_LOG_EVERY_S = 60.0
# not a setting: bounds memory; a key dropped from it is only logged again
_LOGGED_MAX = 1024
# not a setting: bounds the hosts the Health problem lists
_SEEN_MAX = 64

_logged_at: dict[tuple[str, str, str], float] = {}
# Each host's posture as last called in this process, the most recent last.
_seen: dict[str, Posture] = {}

# An Authorization header that names its scheme and no credential carries no key.
_BARE_SCHEMES = frozenset({"basic", "bearer"})


def posture(url: str | httpx.URL, *, keyed: bool) -> Posture:
    """How a call to `url` is sent. plain_http before keyless: an unencrypted send is the
    worse of the two."""
    if httpx.URL(url).scheme != "https":
        return "plain_http"
    return "ok" if keyed else "keyless"


def is_loopback(host: str) -> bool:
    """`localhost`, a `.localhost` name (RFC 6761), or a loopback address literal; never
    resolved, so a name that resolves to loopback is not one."""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or (mapped is not None and mapped.is_loopback)


def carries_key(headers: httpx.Headers) -> bool:
    """Whether a request carries a credential: an Authorization header with more than its
    scheme, or a provider's key header (`KEY_HEADERS`)."""
    auth = headers.get("authorization", "").strip()
    if auth and auth.lower() not in _BARE_SCHEMES:
        return True
    return any(headers.get(name, "").strip() for name in KEY_HEADERS)


def allowed() -> Mapping[str, str]:
    """The hosts model_endpoint_insecure_allowed lists, host → reason, as set now."""
    return parse_insecure_allowed(settings.model_endpoint_insecure_allowed)


async def _restricted_scope(org: str, namespace: str) -> bool:
    """Whether a call for (org, namespace) may carry restricted content; True when the
    directory cannot say."""
    if naming.is_mirror_name(namespace):
        return True
    if namespace:
        from server.auth import authz  # it imports the op modules

        return await authz.may_be_restricted(org, namespace)
    try:  # a call naming its org alone: restricted when the org holds a restricted namespace
        names = directory()
        return bool(await names.restricted_set(org) or names.restricted_code_namespaces(org))
    except ClassificationUnavailable:
        return True


async def may_send(url: str, *, keyed: bool, org: str, namespace: str) -> str:
    """'' when a call for (org, namespace) may go to `url`, else HOLD_REASON."""
    if posture(url, keyed=keyed) == "ok":
        return ""
    host = url_host(url)
    if is_loopback(host) or host in allowed():
        return ""
    if org in customer.NOT_AN_ORG:  # the deployment's own call carries no tenant content
        return ""
    return HOLD_REASON if await _restricted_scope(org, namespace) else ""


async def check_request(request: httpx.Request) -> None:
    """Raises ModelEndpointInsecure, before anything is sent, for a call that may not
    carry its scope's content to its endpoint (`may_send`). A request marked
    `loom_posture=no_content` (the gateway's token exchange) carries none."""
    if request.extensions.get("loom_posture") == "no_content":
        return
    url, has_key = str(request.url), carries_key(request.headers)
    host, seen = url_host(url), posture(request.url, keyed=has_key)
    _observe(host, seen)
    if seen == "ok":
        return
    who = customer.attribution()
    if await may_send(url, keyed=has_key, org=who.org, namespace=who.namespace):
        _log_held(host, who.org, who.namespace)
        raise ModelEndpointInsecure(refusal_text(url, seen), hold_s=HOLD_S)


def refusal_text(url: str, seen: Posture) -> str:
    """The refusal: the endpoint by its setting (`settings.model_endpoints`), and its host
    only to a platform admin, as Health names it: a host is deployment detail."""
    label = label_of(url)
    what = f"The model endpoint in {label}" if label else "A model endpoint"
    host = f" ({url_host(url)})" if _platform_admin() else ""
    how = "is plain HTTP" if seen == "plain_http" else "was called with no key"
    return (
        f"{what}{host} {how} and this call is for a restricted scope, so nothing was sent. "
        "A platform admin allows its host with a reason in model_endpoint_insecure_allowed "
        "(Deployment settings, or `loom settings set`), or serves it over https with a key."
    )


def label_of(url: str) -> str:
    """The setting naming the endpoint a call to `url` goes to: of those at its scheme,
    host and port, the one whose path is the longest prefix of its path; '' for none."""
    target = httpx.URL(url)
    origin = (target.scheme, url_host(url), target.port)
    best, depth = "", -2
    for label, root in settings.model_endpoints():
        try:
            parsed = httpx.URL(root)
        except httpx.InvalidURL:
            continue
        if (parsed.scheme, url_host(root), parsed.port) != origin:
            continue
        path = parsed.path.rstrip("/")
        # A root whose path holds the call's beats one that only shares its host.
        score = len(path) if target.path == path or target.path.startswith(path + "/") else -1
        if score > depth:
            best, depth = label, score
    return best


def observed() -> dict[str, Posture]:
    """The posture each host was last called with in this process, at most `_SEEN_MAX`
    hosts, for Health."""
    return dict(_seen)


def _observe(host: str, seen: Posture) -> None:
    _seen.pop(host, None)
    if len(_seen) >= _SEEN_MAX:
        _seen.pop(next(iter(_seen)), None)
    _seen[host] = seen


def _log_held(host: str, org: str, namespace: str) -> None:
    """One WARNING per host and scope a minute: the host, org and namespace, never the
    URL's path or what the call carried."""
    now, key = time.monotonic(), (host, org, namespace)
    if now - _logged_at.get(key, -_LOG_EVERY_S) < _LOG_EVERY_S:
        return
    if len(_logged_at) >= _LOGGED_MAX:
        _logged_at.clear()
    _logged_at[key] = now
    log.warning(
        "model endpoint %s is plain HTTP or keyless: a call for restricted %s/%s was held "
        "(model_endpoint_insecure_allowed lists no such host)",
        host,
        org,
        namespace or "*",
    )


def _platform_admin() -> bool:
    from server.auth import authz
    from server.auth.context import current_auth

    return authz.is_platform_admin(current_auth())


def _reset_for_tests() -> None:
    _logged_at.clear()
    _seen.clear()
