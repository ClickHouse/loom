"""Who acts on a single-user server that only this machine reaches.

With sign-in off and the single-user identity provider a request carries no principal,
and every op that needs one refuses. On a server only this machine reaches
(`reachable_only_locally`: a loopback bind, no public address naming another host,
and no trusted proxy beyond loopback) the caller without a token is the one user,
subject `auth_off_subject()` ("you"), recorded as `human:you`. Two answers:

- `single_user_subject()`: who a request without a token acts as, for the ops that need
  a subject (a fork, a copy, a copy rule, a correction) and for attribution.
- `single_user_person()`: the same subject when the request is the user's own decision
  on content other callers wrote or will read (a skill publish, a proposal accept, a
  curator draft promote, a waiting item's review, a verification). It holds only for a
  call over the HTTP op transport whose ASGI peer address is loopback
  (`bind_http_peer`), never the MCP transport. uvicorn replaces that address with the
  X-Forwarded-For client only for a peer in `LOOM_TRUSTED_PROXIES`, and every such peer is
  loopback here, so a header can turn a loopback peer into another host and never the
  other way. A
  signed-in server gets those decisions from a person independent of the agents that
  wrote the content; one user has no second person, so the agents' tool connection is
  kept from deciding instead. A local process that calls the HTTP port still decides
  as the user, as it can already write memories and procedures that agents load.

Everywhere else (sign-in on, another identity provider, a bind or public address others
reach, a request with a token) both answer '' and every op refuses as before.
"""

from __future__ import annotations

import ipaddress
from contextvars import ContextVar
from urllib.parse import urlsplit

from server.auth import context
from server.auth.public_url import is_loopback_host

# Whether the request in flight came over the HTTP op transport from a loopback peer.
_from_loopback_peer: ContextVar[bool] = ContextVar("loom_http_loopback_peer", default=False)


def bind_http_peer(host: str) -> None:
    """Record the ASGI peer address of an HTTP op call ('' for none, as on a unix
    socket). The MCP transport binds '' for its calls."""
    _from_loopback_peer.set(bool(host) and is_loopback_host(host))


def _trusts_only_loopback(trusted_proxies: str) -> bool:
    """Whether every peer whose X-Forwarded-For uvicorn applies (`trusted_proxies`, its
    `forwarded_allow_ips`) is a loopback address or network. `*`, a host name and
    anything else that is no loopback network answer False."""
    for entry in trusted_proxies.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            if not ipaddress.ip_network(entry, strict=False).is_loopback:
                return False
        except ValueError:
            return False
    return True


def reachable_only_locally() -> bool:
    """Whether only this machine reaches the server: a loopback `bind_host`, no
    `public_base_url` naming another host (a tunnel or proxy to the loopback port), and
    no `trusted_proxies` entry beyond loopback, whose X-Forwarded-For would set the peer
    address `bind_http_peer` reads."""
    from server.settings import settings

    if not is_loopback_host(settings.bind_host):
        return False
    if not _trusts_only_loopback(settings.trusted_proxies):
        return False
    public = settings.public_base_url.strip()
    return not public or is_loopback_host(urlsplit(public).hostname or "")


def single_user_subject() -> str:
    """'you' for a request without a token on a single-user server only this machine
    reaches; '' otherwise."""
    from server.auth.default_namespace import auth_off_subject
    from server.settings import settings

    if context.current_auth() is not None:
        return ""
    if settings.effective_identity_provider() != "single-user":
        return ""
    if not reachable_only_locally():
        return ""
    return auth_off_subject()


def single_user_person() -> str:
    """`single_user_subject()` for a call over the HTTP op transport from a loopback
    peer; '' otherwise."""
    return single_user_subject() if _from_loopback_peer.get() else ""


def acting_subject() -> str:
    """The caller's subject: the token's, else `single_user_subject()`; '' for neither."""
    auth = context.current_auth()
    if auth is not None:
        return auth.subject or ""
    return single_user_subject()
