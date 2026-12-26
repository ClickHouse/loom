"""What a code call over MCP answers where Loom has no answer about the repository or the
symbol asked for, and what it says first when the answer is about a repository the
client may not be in. What `initialize` says to a client that names no repository.

An agent that reads an error tries again or drops the tool. A repository no index holds, a
name that is no index and a symbol no index holds are therefore plain answers: `isError`
is false, `source_note` says what to do, and `abstain_code` names the case. HTTP keeps its
status codes. A repository the caller is told of but may not read stays an error.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from server.auth import bot_flags, tenancy
from server.auth.authz import check_acted_for, may_act_in_org
from server.code.app.common import name_a_namespace
from server.code.app.repo_scope import namespace_repo_tag
from server.code.app.source import (
    CodeSource,
    readable_code,
    resolve_code_source,
    single_user_org,
    unbound_connection,
)
from server.code.app.symbol.not_found import SymbolNotFoundError, near_names
from server.code.domain.clients import listed
from server.code.domain.index.repos import registry_unread
from server.code.domain.scope import current_code_scope
from server.core.errors import OrgNotFoundError, OrgSuspendedError
from server.core.invisible_chars import json_literal
from server.core.naming import present
from server.transport import gates

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.auth.jwt import AuthInfo
    from server.code.api.models_history import CodeSymbolHistoryOutput
    from server.operations.base import Operation

# These codes are only in an MCP body: `CodeSearchOutput.abstain_code` is a closed enum, on
# which an SDK of an earlier build fails.
ABSTAIN_REPO_NOT_INDEXED: Final = "repo_not_indexed"
ABSTAIN_UNKNOWN_NAMESPACE: Final = "unknown_namespace"
ABSTAIN_SYMBOL_NOT_FOUND: Final = "symbol_not_found"

NOT_INDEXED: Final = (
    "Loom does not index this repository{named}. Use grep and Read here; the other Loom code "
    "tools will answer the same. An admin can add it in the dashboard under "
    "Sources > Repositories."
)
CHECKOUT_NOT_INDEXED: Final = "This checkout is not indexed."
OTHER_REPOSITORY: Final = (
    "This answer is about `{repo}`: its paths and lines are not in your files."
)
READ_THE_CHECKOUT: Final = "Use grep and Read for this checkout."
DEFAULTED: Final = (
    "From {place}, {which}. If your checkout is {another}, these paths and lines are not in "
    "your files: use grep and Read."
)
# By the basis of a repository that no header and no argument named.
WHICH: Final = {
    "only_readable": "the only repository you can read here",
    "deployment_default": "this server's default repository",
}
ONE_REPO: Final = (
    "Code tools answer from {place}, the only repository you can read here. If your checkout "
    "is {another}, use grep and Read."
)
ONE_REPO_TAG: Final = "Put the tag `{tag}` on memories about its code."
UNBOUND: Final = (
    "This connection is not bound to a repository, so Loom cannot tell which one you are in. "
    "You can read {repos}. Only when you work in one of these, pass its `namespace` to code "
    "tools and put its tag on memories about its code. In any other repository use grep and "
    "Read."
)
BIND: Final = (
    "Tell the user: to bind this client to a repository, set the header "
    "`X-Loom-Code-Scope: {org}/{namespace}` in the project's own MCP config, not in a "
    "user-wide one."
)
# The most repositories a client that names none is told of.
REPOS_NAMED: Final = 3
UNKNOWN_NAME: Final = (
    "No code index is named `{name}`. Did you mean {near}? Send one of them as `namespace`."
)
NO_DEFINITION_NAMED: Final = "No definition named `{name}` is indexed{detail}."
NO_DEFINITION_WITH_ID: Final = "No definition with id `{symbol_id}` is indexed{detail}."

# The list each op answers with, empty for a symbol no index holds.
_EMPTY_LIST: Final = {
    "code.callers": "edges",
    "code.callees": "edges",
    "code.impact": "impacted_symbols",
    "code.examples": "examples",
}
# Arguments that name what a code read reads in place of `namespace`.
_NAMES_ANOTHER_WAY: Final = ("namespaces", "repo_group", "repo")


def reads_a_repository(op: Operation, arguments: dict[str, Any]) -> bool:
    """Whether the call is a code read of the one repository its `namespace` names. An op
    that finds its namespaces itself, one that writes and a call that names repositories
    another way are not."""
    return (
        op.name.startswith("code.")
        and op.read_only
        and not op.skip_namespace_authz
        and "namespace" in op.input_model.model_fields
        and not any(arguments.get(name) for name in _NAMES_ANOTHER_WAY)
    )


async def bind_source(
    op: Operation, arguments: dict[str, Any], auth: AuthInfo | None, named: str
) -> CodeSource | None:
    """The source of a code read whose caller named `named` ("" for none), with the
    namespace it reads left in `arguments` for the gate, and with it the org a call with no
    token acts in where nothing names one (`single_user_org`): no tool lists an `org` for
    its client to send. The code scope has filled both by now, whether or not the caller is
    told of the repository it names. None where the call goes on as it is: another kind of
    call, one the gate refuses whatever it names (an org the caller may not act in, a
    grants-only bot), so that no answer confirms a name, and a registry that is not read
    yet. The audience is known only once the arguments are validated, so a call that names
    one, or whose token does, gets no `only_readable`: its refusal names what the audience
    reads too."""
    if not reads_a_repository(op, arguments) or registry_unread():
        return None
    org = gates.org_for_op(op.name, arguments.get("org"), auth)
    if not org and auth is None and (org := single_user_org()):
        arguments["org"] = org
    if not org:
        return None
    if auth is not None and (not may_act_in_org(auth, org) or bot_flags.refuses_op(auth, op)):
        return None
    audience = present(arguments.get("audience")) or (auth is not None and auth.aud_principal)
    source = await resolve_code_source(org, named, auth, for_audience=bool(audience))
    if source.basis in ("scope", "only_readable"):
        arguments["namespace"] = source.namespace
    elif source.basis != "named":
        arguments.pop("namespace", None)  # the gate fills the default in, or refuses
    return source


def with_source(body: dict[str, Any], source: CodeSource | None) -> dict[str, Any]:
    """`body` led by what the reader has to know of the repository it is about: a
    `source_note` where that is not the checkout's or may not be, and `source_basis` for a
    repository the caller did not name. A note the body has follows the source's."""
    if source is None or source.basis == "named":
        return body
    note = " ".join(filter(None, (_about_the_source(source), body.get("source_note"))))
    lead = {"source_note": note} if note else {}
    rest = {k: v for k, v in body.items() if k != "source_note"}
    return {**lead, "source_basis": source.basis, **rest}


def _about_the_source(source: CodeSource) -> str:
    repo = source.repo or source.namespace
    if not (source.other or source.unindexed):
        which = WHICH.get(source.basis)
        return DEFAULTED.format(which=which, **_place(repo, source.branch)) if which else ""
    sentences = [OTHER_REPOSITORY.format(repo=repo)]
    if source.unindexed:
        sentences.insert(0, CHECKOUT_NOT_INDEXED)
    if source.basis != "scope":  # a person who scoped the connection wants that repository
        sentences.append(READ_THE_CHECKOUT)
    return " ".join(sentences)


def _place(repo: str, branch: str) -> dict[str, str]:
    """The words for what a namespace indexes, and for a checkout of anything else. A
    `branch` that is no trunk is named: an agent in a checkout of the trunk would else take
    its paths and lines for its own."""
    if branch:
        return {
            "place": f"branch `{branch}` of `{repo}`",
            "another": "another repository or branch",
        }
    return {"place": f"`{repo}`", "another": "another one"}


async def connection_binding(auth: AuthInfo, *, for_audience: bool) -> tuple[str, str]:
    """Where the code reads of this connection that name no namespace are sent, for its
    `initialize`: the binding `record_code_connection` counts, and what to tell the agent,
    "" where the connection names its checkout or each answer says it, and where its
    answers are `for_audience`, which may not read what the caller does. ("", "") while the
    registry is not read, and where what the caller reads is not known. Raises where the
    org's cell or state cannot be read."""
    if registry_unread():
        return "", ""
    scope = current_code_scope()
    org = scope[0] if scope else gates.org_for_op("code.search", None, auth)
    if not org or not may_act_in_org(auth, org):
        return "refused", ""
    # What `tenancy.acted_for_and_held` refuses at each call. A handshake places and
    # records no org, so one its first call would place counts as refused too.
    try:
        await check_acted_for(auth, org)
        if not await tenancy.is_held(org, unread_raises=True):
            return "refused", ""
        await tenancy.check_registry(org)
    except (PermissionError, OrgSuspendedError, OrgNotFoundError):
        return "refused", ""
    source = await resolve_code_source(org, "", auth, for_audience=for_audience)
    if source.basis == "scope":
        return "bound", ""
    if source.basis == "only_readable":
        said = [ONE_REPO.format(**_place(source.repo, source.branch))]
        if tag := namespace_repo_tag(org, source.namespace):
            said.append(ONE_REPO_TAG.format(tag=tag))
        return "defaulted", " ".join(said)
    if source.basis == "deployment_default":
        return "defaulted", ""
    if for_audience or not unbound_connection():
        return "refused", ""
    readable = await readable_code(auth, org)
    if readable is None:
        return "", ""
    if not readable.repositories:
        return "refused", ""
    repos = [
        f"{_place(r.repo, r.branch)['place']} (namespace `{r.namespace}`"
        f"{f', tag `{r.tag}`' if r.tag else ''})"
        for r in readable.repositories[:REPOS_NAMED]
    ]
    return "refused", UNBOUND.format(repos=listed(repos))


def bind_remedy(org: str, readable: Sequence[str]) -> str:
    """What a client that names no repository is told to do about a code call that names no
    namespace: name one of `readable`, one for each repository, and bind the client, with
    the first as the example."""
    remedy = name_a_namespace(readable, shown=REPOS_NAMED)
    return f"{remedy}. {BIND.format(org=org, namespace=readable[0])}" if readable else remedy


def not_indexed(name: str = "") -> dict[str, Any]:
    """The tool result for a repository no index holds; `name` as the call gave it."""
    note = NOT_INDEXED.format(named=f" (`{name}`)" if name else "")
    return _answer({"source_note": note, "abstain": True, "abstain_code": ABSTAIN_REPO_NOT_INDEXED})


def unknown_namespace(name: str, near: list[str]) -> dict[str, Any]:
    """The tool result for a code read of `name`, which names no index: the names near it,
    or, with none, a repository no index holds."""
    if not near:
        return not_indexed(name)
    names = listed([f"`{n}`" for n in near], "or")
    return _answer(
        {
            "source_note": UNKNOWN_NAME.format(name=name, near=names),
            "did_you_mean": near,
            "abstain": True,
            "abstain_code": ABSTAIN_UNKNOWN_NAMESPACE,
        }
    )


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    content = [{"type": "text", "text": json_literal(body)}]
    return {"content": content, "isError": False, "structuredContent": body}


async def symbol_not_found(op_name: str, missing: SymbolNotFoundError) -> dict[str, Any]:
    """The answer of a graph op whose symbol no index holds: its list empty, and the names
    near the one sent. A symbol id wins over a name sent with it, so the note is about the
    id, the one looked up; an id is near no other, so without a name none is read."""
    note = (
        NO_DEFINITION_WITH_ID.format(symbol_id=missing.symbol_id, detail=missing.detail)
        if missing.symbol_id
        else NO_DEFINITION_NAMED.format(name=missing.name, detail=missing.detail)
    )
    return {
        "source_note": note,
        "abstain": True,
        "abstain_code": ABSTAIN_SYMBOL_NOT_FOUND,
        "candidates": await near_names(missing.org, missing.namespace, missing.name),
        **({_EMPTY_LIST[op_name]: []} if op_name in _EMPTY_LIST else {}),
    }


async def with_near_names(
    result: CodeSymbolHistoryOutput, org: str, namespace: str, asked: Any
) -> CodeSymbolHistoryOutput | dict[str, Any]:
    """`result`, the `code.symbol_history` answer to `asked`, led by what the graph ops say
    of a symbol no index holds, where its symbol did not resolve: that op raises no error."""
    if "symbol_unresolved" not in result.causes:
        return result
    missing = SymbolNotFoundError(org, namespace, name=asked.name, symbol_id=asked.symbol_id)
    said = await symbol_not_found("code.symbol_history", missing)
    return {**said, **result.model_dump(mode="json", exclude=set(said))}
