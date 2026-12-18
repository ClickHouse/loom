"""The namespace a `loom` command that names none reads or writes: the token's default, as
the server resolves it for MCP and the token mint (`GET /v1/me/default-namespace`), never
a claim's `*`. Every command that defaults a namespace asks `default_namespace`."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loom.errors import NotFound

if TYPE_CHECKING:
    from loom.agent import Agent

# The namespace a call with no token names: the stock single-user one. A server whose
# LOOM_DEFAULT_NAMESPACE names another serves its own there, which --namespace names.
NO_TOKEN = "local"


async def default_namespace(agent: Agent, cmd: str, *, org_named: bool, quiet: bool = False) -> str:
    """The namespace `agent`'s calls take when the command `cmd` names none. With no
    token, `local`. With one, the namespace the server names for it in `agent.org`, said
    on standard error unless `quiet`. A `*` or org-less token whose run names no org
    (`org_named`) acts in the org the server answers for it, as MCP does, so `agent.org`
    becomes that org. With none (the token has no default, `agent.org` is not the
    answer's org, or the server is older than the route, which answers 404), "" after a
    line that says to pass --namespace: a call with "" names no namespace, which an op
    that needs one refuses. Any other refusal of the route is raised."""
    claims = agent.transport.token_claims()
    if claims is None:
        return NO_TOKEN
    answer: Mapping[str, Any]
    try:
        answer = await agent.account.default_namespace()
    except NotFound:  # a server older than the route
        answer = {}
    org = str(answer.get("org") or "")
    if org and not org_named and (claims.org or "*") == "*":
        agent.org = org
    namespace = str(answer.get("namespace") or "") if org == agent.org else ""
    if namespace:
        if not quiet:
            said = f"namespace {namespace}, this token's default (--namespace names another)"
            print(_shown(f"{cmd}: {said}"), file=sys.stderr)
        return namespace
    if not quiet:
        print(
            _shown(f"{cmd}: {_no_default(answer, org, agent.org)}; pass --namespace"),
            file=sys.stderr,
        )
    return ""


def _no_default(answer: Mapping[str, Any], org: str, asked: str) -> str:
    """Why the command has no namespace to default to."""
    if not answer:
        return "this server does not say where a call that names no namespace lands"
    if org != asked:
        return f"this token's default namespace is in org {org}, not {asked}"
    readable = [str(ns) for ns in answer.get("readable") or []]
    if readable:
        return f"this token has no default namespace (it reads {', '.join(readable)})"
    return f"this token has no default namespace and reads none in {org}"


def _shown(text: str) -> str:
    """`text` on one terminal line: a name the server sent is shown with every character
    that is not printable escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
