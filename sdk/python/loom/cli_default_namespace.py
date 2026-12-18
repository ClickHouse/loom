"""The org and namespace a `loom` command acts in when its run names none: the token's, as
the server resolves them for MCP and the token mint (`GET /v1/me/default-namespace`), never
a claim's `*`. Every command that takes them from the token asks `take_identity`."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loom.errors import AuthInsufficient, NotFound

if TYPE_CHECKING:
    from loom.agent import Agent

# The namespace a call with no token names: the stock single-user one. A server whose
# LOOM_DEFAULT_NAMESPACE names another serves its own there, which --namespace names.
NO_TOKEN = "local"


async def take_identity(
    agent: Agent,
    cmd: str,
    *,
    org: str,
    namespace: str,
    defaults: bool = True,
    quiet: bool = False,
    fallback_org: str = "dev",
    plane: bool = False,
) -> None:
    """Set `agent.org`, and `agent.namespace` where the command `cmd` defaults it, for a
    run that names `org` and `namespace` ('' for none).

    The org is `org`, else the token's, else `fallback_org`. A `*` or org-less token
    whose run names no org acts in the org the server answers for it, as MCP does,
    whatever namespace the run names, so one token never acts in two orgs. A command
    whose ops act in their plane's org (`plane`: a code op, or a tracker op whose org is
    optional) sends such a token's call with no org instead, and the server takes the
    plane's (`LOOM_CODE_ORG`), as MCP and `loom repo-group` do.

    The namespace is `namespace`, else, when the command `defaults` one, the token's
    default: with no token `local`; with one, the namespace the server names for it in
    `agent.org`. With none (the token has no default, `agent.org` is not the answer's
    org, the server is older than the route and answers 404, or the token is one the
    route does not serve, such as an end user's, which it answers 403), "" after a line
    that says to pass --namespace: a call with "" names no namespace, which an op that
    needs one refuses. Any other refusal of the route is raised.

    A line on standard error, unless `quiet`, names the namespace defaulted and the org
    the server's answer moved the command to."""
    claims = agent.transport.token_claims()
    token_org = (claims.org if claims else None) or ""
    if plane:
        agent.org = org or ("" if token_org in ("", "*") else token_org)
    else:
        agent.org = org or token_org or fallback_org
    asks = defaults and not namespace
    if claims is None:
        if asks:
            agent.namespace = NO_TOKEN
        return
    switches = not (org or plane) and token_org in ("", "*")
    if not (asks or switches):
        return
    why = ""
    answer: Mapping[str, Any] = {}
    try:
        answer = await agent.account.default_namespace()
    except NotFound:  # a server older than the route
        why = "this server does not say where a call that names no namespace lands"
    except AuthInsufficient:  # a token the route does not serve, such as an end user's
        why = "this token may not ask the server for its default namespace"
    answered = str(answer.get("org") or "")
    switched = switches and bool(answered) and answered != agent.org
    if switched:
        agent.org = answered
    moved = f"org {answered}, this token's; " if switched else ""
    if asks:
        agent.namespace = str(answer.get("namespace") or "") if answered == agent.org else ""
    if quiet:
        return
    if not asks:
        if switched:
            _say(f"{cmd}: org {answered}, this token's (--org names another)")
    elif agent.namespace:
        default = f"namespace {agent.namespace}, this token's default (--namespace names another)"
        _say(f"{cmd}: {moved}{default}")
    else:
        _say(f"{cmd}: {moved}{why or _no_default(answer, answered, agent.org)}; pass --namespace")


def command_name(args: argparse.Namespace) -> str:
    """`loom <command> <action>` as the run named them, for a line the command prints."""
    words = ("loom", getattr(args, "cmd", None), getattr(args, "action", None))
    return " ".join(word for word in words if isinstance(word, str) and word)


def _no_default(answer: Mapping[str, Any], org: str, asked: str) -> str:
    """Why the command has no namespace to default to."""
    if not org:
        return "the server names no org for this token"
    if org != asked:
        return f"this token's default namespace is in org {org}, not {asked}"
    readable = [str(ns) for ns in answer.get("readable") or []]
    if readable:
        return f"this token has no default namespace (it reads {', '.join(readable)})"
    return f"this token has no default namespace and reads none in {org}"


def _say(text: str) -> None:
    """`text` on one line of standard error: a name the server sent is shown with every
    character that is not printable escaped."""
    print("".join(c if c.isprintable() else repr(c)[1:-1] for c in text), file=sys.stderr)
