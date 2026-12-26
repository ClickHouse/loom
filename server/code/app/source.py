"""Which repository a code call reads when it names none.

The connection may say where it works: the code scope the plugin resolved for the
checkout, and the tag of the checkout's repository. The first of these that names a
repository the caller is told of decides, else the deployment's default. A client that
says nothing of where it works takes that default only where its caller reads it, and else
the one repository its caller reads, unless the answer is for an audience. The choice
grants nothing: the gate authorizes it as a namespace the call named.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from server.auth import reach
from server.auth.authz import reads_for_wording
from server.auth.fail_closed import note_answered_unverified
from server.code.app.repo_scope import namespace_repo_tag, repo_names
from server.code.app.repos import known_readable_namespaces, repo_slug
from server.code.domain.index.repos import (
    configured_repos,
    default_code_namespace,
    derived_once,
    repo_for_namespace,
    repo_members,
)
from server.code.domain.scope import current_code_scope
from server.core import limiter_errors, request_work
from server.core.errors import ValidationError
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.identity.app.directory import access_trunk
from server.identity.app.namespace_membership import kept_from
from server.memory.domain.request_repo import current_request_client, current_request_repo
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

log = logging.getLogger(__name__)

Basis = Literal["named", "scope", "deployment_default", "only_readable", "none"]


@dataclass(frozen=True, slots=True)
class CodeSource:
    """The code namespace a call reads and why (`basis`)."""

    namespace: str  # "" with basis `none`
    basis: Basis
    repo: str = ""  # its owner/name, "" where it is not a configured repository
    other: bool = False  # the checkout is known to be another repository
    # The checkout is known and is no repository the caller is told of; never beside a scope.
    unindexed: bool = False
    branch: str = ""  # of a default only: the branch it indexes, "" for its repository's trunk


@dataclass(frozen=True, slots=True)
class ReadableRepo:
    """A repository the caller reads."""

    repo: str  # owner/name
    namespace: str  # the first of `repos.repo_members`, or the first branch's the caller reads
    tag: str  # `repo:<id>`, "" where its entry has no id
    branch: str  # the one `namespace` indexes, "" for the repository's trunk


@dataclass(frozen=True, slots=True)
class ReadableCode:
    """What a caller reads of an org's code."""

    namespaces: list[str]  # sorted
    repositories: tuple[ReadableRepo, ...]  # by name


# not a setting: how long a caller granted a second repository keeps the first as its
# default; each answer names the repository, and the gate decides each call.
READABLE_TTL_S: Final = 60.0
# By org, token id and subject: a trusted caller's one token acts for many.
_readable: TtlCache[tuple[str, str, str], ReadableCode] = TtlCache(
    READABLE_TTL_S, name="code.readable", maxsize=2048
)


def unbound_connection() -> bool:
    """Whether the request says nothing of where its client works: no code scope, no
    repository, and no plugin. A plugin names the checkout, so one that did not could not
    find it, which says nothing about how the client is set up."""
    return not (current_code_scope() or current_request_repo() or current_request_client())


def single_user_org() -> str:
    """The org a code read with no token acts in where it names none and no code org is set:
    on a single-user server, whose user reads every repository, the org that holds them
    all. "" where several orgs do, and on any other server."""
    orgs = {c.org for c in configured_repos()} if _single_user() else set()
    return orgs.pop() if len(orgs) == 1 else ""


def _single_user() -> bool:
    return settings.effective_identity_provider() == "single-user"


async def resolve_code_source(
    org: str, namespace: str, auth: AuthInfo | None, *, for_audience: bool = False
) -> CodeSource:
    """The source of a code call in `org` that names `namespace` ("" for none). A
    repository the caller is not told of (`_shown`) counts as one that is not configured,
    so the two give the same answer. An answer `for_audience` never takes the one
    repository its caller reads, which the audience may not, nor does a call with no token
    on a server that is not single-user. RegistryUnread while the registry is not read."""
    if namespace:
        return CodeSource(namespace, "named")
    repo_id = current_request_repo()
    checkout = f"repo:{repo_id}" if repo_id else ""
    scope = current_code_scope()
    scoped = scope[1] if scope and scope[0] == org else ""
    with derived_once():
        if scoped and await _shown(auth, org, scoped):
            other = await _is_another(auth, org, checkout, scoped)
            return CodeSource(scoped, "scope", _repo_name(org, scoped), other)
        name, trunk = await _checkout_repo(auth, org, checkout)
        if trunk:
            return CodeSource(trunk, "scope", name)
        # A scope of another org says where the checkout is indexed, so this org not
        # holding it does not make it unindexed.
        unindexed = bool(scoped or (checkout and scope is None))
        default = served_default(org)
        if (
            unbound_connection()
            and not for_audience
            and (auth is not None or _single_user())
            and not await _reads_default(auth, org, default)
        ):
            readable = await readable_code(auth, org)
            if readable is not None:
                if len(readable.repositories) == 1:
                    [only] = readable.repositories
                    return CodeSource(
                        only.namespace, "only_readable", only.repo, branch=only.branch
                    )
                # A check that failed says no too, so the list decides.
                if default not in readable.namespaces:
                    default = ""  # the gate refuses the deployment's
        if default:
            return CodeSource(
                default,
                "deployment_default",
                _repo_name(org, default),
                bool(checkout),
                unindexed,
                _branch(org, default),
            )
        return CodeSource("", "none", unindexed=unindexed)


async def _reads_default(auth: AuthInfo | None, org: str, default: str) -> bool:
    """Whether there is a `default` and the caller reads it, as one with no token does."""
    return bool(default) and (auth is None or await reads_for_wording(auth, org, default))


async def readable_code(auth: AuthInfo | None, org: str) -> ReadableCode | None:
    """What the caller reads of the code of `org`, looked up once a request and, where it
    reads any, kept for `READABLE_TTL_S`. None where that is not known: the caller's budget
    for the lookup is spent, or a read of it failed. For an audience that narrows the
    request, what both read, never from or into what is kept, which is the caller's own."""
    if reach.narrowed():
        return await _look_up(auth, org)
    key = (org, auth.token_id, auth.subject) if auth is not None else (org, "", "")
    if (kept := _readable.get(key)) is not None:
        return kept
    work = request_work.current()
    asked: dict[tuple[str, str, str], ReadableCode | None]
    asked = work.readable_code if work is not None else {}
    if key in asked:
        return asked[key]
    readable = asked[key] = await _look_up(auth, org)
    # A caller that reads none is told to join one, which its next call has to see.
    if readable is not None and readable.namespaces:
        _readable.put(key, readable)
    return readable


async def _look_up(auth: AuthInfo | None, org: str) -> ReadableCode | None:
    """`readable_code`, read now. A failed read makes a refusal of the call the server's; a
    spent budget is the caller's own limit."""
    if not code_names_rate_limit(auth, org):
        return None
    try:
        namespaces = await known_readable_namespaces(auth, org)
        if namespaces is not None:
            return ReadableCode(namespaces, _repositories(org, namespaces))
    except Exception as e:  # noqa: BLE001 — the call is answered as with no default
        log.warning("readable code of %s unread: %s", log_value(org), log_value(e))
    note_answered_unverified()
    return None


def _repositories(org: str, namespaces: Sequence[str]) -> tuple[ReadableRepo, ...]:
    """The repositories `namespaces` index, by name. Its branches are one repository, also
    where an entry spells its name another way or fetches it from a mirror."""
    readable = frozenset(namespaces)
    named: dict[str, str] = {}  # trunk -> the namespace that stands for the repository
    with derived_once():
        names = repo_names(org)
        for ns in namespaces:
            _, trunk = names.get(namespace_repo_tag(org, ns), ("", ""))
            trunk = _first_entry(org, trunk or ns)
            named[trunk] = trunk if trunk in readable else named.get(trunk, ns)
        found = [
            ReadableRepo(_repo_name(org, ns), ns, namespace_repo_tag(org, ns), _branch(org, ns))
            for ns in named.values()
        ]
    return tuple(sorted(found, key=lambda r: (r.repo, r.namespace)))


def code_names_rate_limit(auth: AuthInfo | None, org: str) -> bool:
    """Whether the caller's readable code namespaces may be read in `org` for a call that
    names none. Such a call drew no bucket, and the lookup makes code.repos' reads: it
    draws that op's buckets from a slot of the caller's own (its token's org and subject;
    one slot for the callers with no token), so no other caller's calls and no
    namespace's name can use it up, and each lookup still counts against the org's shared
    bucket. A limiter that fails leaves the names unread, since the answer needs none, and
    is logged and listed as the limiter's other failures are (`limiter_errors.note`)."""
    from server.core.ratelimit import caller_slot, get_limiter

    try:
        slot = caller_slot("code-namespace-hint", auth)
        return get_limiter().check(slot, "code.repos", org=org).allowed
    except Exception as e:  # noqa: BLE001 — a limiter error leaves the names unread
        limiter_errors.note("hint", "code.repos", e)
        return False


async def _shown(auth: AuthInfo | None, org: str, namespace: str) -> bool:
    """Whether the caller is told that `namespace` is a repository of `org`: it is
    configured, and the listings do not keep it from the caller, or the gate lets the
    caller read it. A standard namespace is decided with no read. One kept from the caller
    because a read failed gives the answer of any other, and the request is the server's."""
    if repo_for_namespace(org, namespace) is None:
        return False
    if auth is None:
        return True
    kept, unread = await kept_from(auth, org, namespace)
    if not kept or await reads_for_wording(auth, org, namespace):
        return True
    if unread:
        note_answered_unverified()
    return False


async def _checkout_repo(auth: AuthInfo | None, org: str, checkout: str) -> tuple[str, str]:
    """(owner/name, trunk namespace) of the repository of `org` tagged `checkout`;
    ("", "") for no tag and for a repository the caller is not told of."""
    name, trunk = repo_names(org).get(checkout, ("", "")) if checkout else ("", "")
    return (name, trunk) if trunk and await _shown(auth, org, trunk) else ("", "")


async def _is_another(auth: AuthInfo | None, org: str, checkout: str, scoped: str) -> bool:
    """Whether the tag `checkout` is that of another repository of `org` than the one
    `scoped` indexes. The plugin finds the scope by owner/name, while the tag hashes the
    host too: a remote written with an SSH alias, or an entry that fetches a mirror, gives
    one repository two tags. So a tag of no repository the caller is told of says nothing."""
    if checkout == namespace_repo_tag(org, scoped):
        return False
    _, trunk = await _checkout_repo(auth, org, checkout)
    return bool(trunk) and _first_entry(org, trunk) != _first_entry(org, scoped)


def _first_entry(org: str, namespace: str) -> str:
    """The namespace that stands for every entry of `namespace`'s `repo`, a fork's under
    that name included; "" for no repository."""
    cfg = repo_for_namespace(org, namespace)
    return repo_members(org, cfg.repo)[0].namespace if cfg is not None else ""


def _repo_name(org: str, namespace: str) -> str:
    cfg = repo_for_namespace(org, namespace)
    return (repo_slug(cfg.repo) or cfg.repo) if cfg is not None else ""


def _branch(org: str, namespace: str) -> str:
    """The branch `namespace` indexes, "" for its repository's trunk and for no repository.
    One on `main` is not always that trunk: the operator may have marked another."""
    cfg = repo_for_namespace(org, namespace)
    if cfg is None or access_trunk(org, namespace) == namespace:
        return ""
    return cfg.git_branch


def served_default(org: str) -> str:
    """The deployment's default code namespace, which a code tool that names none reads;
    "" for one it refuses."""
    try:
        return default_code_namespace(org)
    except ValidationError:
        return ""
