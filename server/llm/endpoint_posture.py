"""Whether a model call may carry restricted content to its endpoint.

A plain-HTTP endpoint lets anyone on the path read what is sent, and a keyless one
answers whoever reaches it. A call for a restricted scope goes to such an endpoint only
when its host is loopback (`server.auth.public_url.is_loopback_host`, never resolved) or
`model_endpoint_insecure_allowed` lists it with a reason; otherwise the model client
refuses it before a byte leaves (`check_request`, run by
`server.clients._http._on_request` on every request and every redirect hop). A sender off
the model client asks the same through `check`.

The scope is the call's attribution (`customer.attribution`), and the namespaces of the
text it carries that was read elsewhere (`carrying`: a rerank's candidates). It is
restricted when one of them is a mirror, a namespace the directory may restrict (True
when the directory cannot say), or no single namespace: a call for the whole org may
carry any of its namespaces' text, a mirror's included. A job's batch therefore keeps each
namespace's rows apart while some endpoint may hold a call (`splits`), so one restricted
namespace holds only its own rows. A search embeds its query under the request's own
namespace: the caller's text, not content of the namespaces it reads. A call naming no
org (the deployment's own: the startup probe, the recalibration pairs) carries no tenant
content; one made under `customer.system` inside a request for an org (a corpus
calibration) is judged by that org, as `customer.require` judges the switch.

A refused call raises `ModelEndpointInsecure`, a `ModelCallRefused`: a request answers
503 MODEL_ENDPOINT_INSECURE, a background job leaves the scope's work for `HOLD_S` with
no attempt spent, and a reranker or classifier keeps its input order or the caller's
type. Each host's posture as last called is kept for the `model_endpoint_insecure`
Health problem (`observed`).
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar
from typing import Literal

import httpx

from server.auth.public_url import is_loopback_host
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

# A namespace naming none: the attribution of a call for the whole org.
_WHOLE_ORG = ("", "-", "*")

_logged_at: dict[tuple[str, str, str], float] = {}
# Each host's posture as last called in this process, the most recently changed last.
_seen: dict[str, Posture] = {}
# The namespaces the text of the calls made inside `carrying` was read from.
_carried: ContextVar[frozenset[str]] = ContextVar("loom_posture_carried", default=frozenset())

# An Authorization header that names its scheme and no credential carries no key.
_BARE_SCHEMES = frozenset({"basic", "bearer"})


def posture(url: str | httpx.URL, *, keyed: bool) -> Posture:
    """How a call to `url` is sent. plain_http before keyless: an unencrypted send is the
    worse of the two."""
    scheme = url.scheme if isinstance(url, httpx.URL) else httpx.URL(url.strip()).scheme
    if scheme != "https":
        return "plain_http"
    return "ok" if keyed else "keyless"


def carries_key(headers: httpx.Headers) -> bool:
    """Whether a request carries a credential: an Authorization header with more than its
    scheme, or a provider's key header (`KEY_HEADERS`). A credential in the URL's query
    string is not one."""
    auth = headers.get("authorization", "").strip()
    if auth and auth.lower() not in _BARE_SCHEMES:
        return True
    return any(headers.get(name, "").strip() for name in KEY_HEADERS)


def allowed() -> Mapping[str, str]:
    """The hosts model_endpoint_insecure_allowed lists, host → reason, as set now."""
    return parse_insecure_allowed(settings.model_endpoint_insecure_allowed)


@contextlib.contextmanager
def carrying(namespaces: Iterable[str]) -> Iterator[None]:
    """Model calls made inside this block also carry text read from `namespaces` (a
    rerank's candidates from a search across namespaces or a mirror), so each is judged by
    those as well as by the namespace it is for. A blank name is the call's own."""
    token = _carried.set(_carried.get() | {ns for ns in namespaces if ns})
    try:
        yield
    finally:
        _carried.reset(token)


async def _restricted_scope(org: str, namespaces: Iterable[str]) -> bool:
    """Whether a call carrying text of `namespaces` of `org` may carry restricted content;
    True when the directory cannot say."""
    names = set(namespaces)
    if any(ns in _WHOLE_ORG or naming.is_mirror_name(ns) for ns in names):
        return True
    from server.auth import authz  # it imports the op modules

    for ns in names:
        if await authz.may_be_restricted(org, ns):
            return True
    return False


async def _held(host: str, org: str, namespace: str) -> bool:
    """Whether a plain-HTTP or keyless call to `host` for (org, namespace), with the text
    `carrying` names, is held."""
    if is_loopback_host(host) or host in allowed():
        return False
    if org in customer.NOT_AN_ORG:  # the deployment's own call carries no tenant content
        return False
    return await _restricted_scope(org, {namespace, *_carried.get()})


async def may_send(url: str, *, keyed: bool, org: str, namespace: str) -> str:
    """'' when a call for (org, namespace) may go to `url`, else HOLD_REASON."""
    if posture(url, keyed=keyed) == "ok":
        return ""
    return HOLD_REASON if await _held(url_host(url), org, namespace) else ""


async def check(url: str, *, keyed: bool, org: str, namespace: str) -> None:
    """Raises ModelEndpointInsecure, logged, before a sender off the model client posts a
    call for (org, namespace) that may not go to `url` (`may_send`)."""
    seen = posture(url, keyed=keyed)
    if seen != "ok":
        await _refuse_if_held(url, url_host(url), seen, org, namespace)


async def check_request(request: httpx.Request) -> None:
    """Raises ModelEndpointInsecure, before anything is sent, for a call that may not
    carry its scope's content to its endpoint (`may_send`). A request marked
    `loom_posture=no_content` (the gateway's token exchange) carries none."""
    if request.extensions.get("loom_posture") == "no_content":
        return
    url = request.url
    seen = posture(url, keyed=carries_key(request.headers))
    host = url.raw_host.decode("ascii").lower().rstrip(".")
    _observe(host, seen)
    if seen != "ok":
        who = customer.attribution()
        await _refuse_if_held(str(url), host, seen, who.org, who.namespace)


async def _refuse_if_held(url: str, host: str, seen: Posture, org: str, namespace: str) -> None:
    if await _held(host, org, namespace):
        _log_held(host, org, namespace)
        raise ModelEndpointInsecure(refusal_text(url, seen), hold_s=HOLD_S)


def splits() -> bool:
    """Whether a job's batch keeps each namespace's rows apart (`identity.split_by`), so
    each call is judged by its own namespace: while some endpoint may hold a call (one of
    `insecure_hosts` that is not allowed), a call for the whole org would hold every
    namespace's rows. With none, an org's rows share calls."""
    exempt = allowed()
    return any(host not in exempt for host in insecure_hosts(settings.model_endpoints(), _seen))


def insecure_hosts(
    endpoints: Iterable[tuple[str, str]], seen: Mapping[str, str]
) -> dict[str, tuple[str, str]]:
    """Each host, not loopback, that an endpoint (setting, URL) names over plain HTTP, or
    that `seen` records as last called plain HTTP or keyless: host → (posture, source),
    the source `settings` or `runtime`."""
    found: dict[str, tuple[str, str]] = {}
    for _, url in endpoints:
        if (host := url_host(url)) and posture(url, keyed=True) == "plain_http":
            found[host] = ("plain_http", "settings")
    for host, how in seen.items():
        if how != "ok":
            found.setdefault(host, (how, "runtime"))
    return {host: how for host, how in found.items() if not is_loopback_host(host)}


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
    if _seen.get(host) == seen:
        return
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
        "model endpoint %s is plain HTTP or keyless: a call for %s/%s that may carry "
        "restricted content was held (model_endpoint_insecure_allowed lists no such host)",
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
