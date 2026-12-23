"""Which repository a code call reads when it names none.

The connection may say where it works: the code scope the plugin resolved for the
checkout, and the tag of the checkout's repository. The first of these that names a
repository the caller is told of decides, else the deployment's default. The choice
grants nothing: the gate authorizes it as a namespace the call named.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from server.auth.authz import reads_for_wording
from server.auth.fail_closed import note_answered_unverified
from server.code.app.repo_scope import namespace_repo_tag, repo_names, trunk_namespace_of
from server.code.app.repos import repo_slug
from server.code.domain.index.repos import (
    default_code_namespace,
    derived_once,
    repo_for_namespace,
)
from server.code.domain.scope import current_code_scope
from server.core.errors import ValidationError
from server.identity.app.namespace_membership import kept_from
from server.memory.domain.request_repo import current_request_repo

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

Basis = Literal["named", "scope", "deployment_default", "none"]


@dataclass(frozen=True, slots=True)
class CodeSource:
    """The code namespace a call reads and why (`basis`)."""

    namespace: str  # "" with basis `none`
    basis: Basis
    repo: str = ""  # its owner/name, "" where it is not a configured repository
    other: bool = False  # the checkout is known to be another repository
    # The checkout is known and is no repository the caller is told of; never beside a scope.
    unindexed: bool = False


async def resolve_code_source(org: str, namespace: str, auth: AuthInfo | None) -> CodeSource:
    """The source of a code call in `org` that names `namespace` ("" for none). A
    repository the caller is not told of (`_shown`) counts as one that is not configured,
    so the two give the same answer. RegistryUnread while the registry is not read."""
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
        default = _default(org)
        if not default:
            return CodeSource("", "none", unindexed=unindexed)
        return CodeSource(
            default, "deployment_default", _repo_name(org, default), bool(checkout), unindexed
        )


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
    return bool(trunk) and trunk != trunk_namespace_of(org, scoped)


def _repo_name(org: str, namespace: str) -> str:
    cfg = repo_for_namespace(org, namespace)
    return (repo_slug(cfg.repo) or cfg.repo) if cfg is not None else ""


def _default(org: str) -> str:
    """The deployment's default code namespace; "" for one it refuses."""
    try:
        return default_code_namespace(org)
    except ValidationError:
        return ""
