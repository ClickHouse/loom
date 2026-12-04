"""The repository namespace a request may read.

A repository keeps what agents read about it beyond its code (its documents
and its decision memories) in one place: its trunk branch's code namespace
(the first of `repos.repo_members`). Every branch of the repository reads that one
namespace, and it carries the repository's own access, so a restricted
repository's documents and decisions are as restricted as its code.
"""

from __future__ import annotations

import logging

from server.auth.authz import row_reach
from server.code.domain.index.repos import (
    RegistryUnread,
    configured_repos,
    derived_once,
    repo_for_namespace,
    repo_members,
)
from server.code.domain.scope import current_code_scope
from server.observability import degradations
from server.operations.base import Role

log = logging.getLogger("loom.repo_scope")


def trunk_namespace_of(org: str, code_namespace: str) -> str:
    """The trunk code namespace of the repository `code_namespace` indexes;
    "" when it is not a repository index."""
    cfg = repo_for_namespace(org, code_namespace)
    if cfg is None:
        return ""
    members = repo_members(org, cfg.repo)
    return members[0].namespace if members else ""


async def readable_repo_namespace(org: str, code_namespace: str) -> str:
    """`trunk_namespace_of`, passed through the gate for the current
    principal (VIEWER); "" when unbound, refused, or the check fails (closed). A grant
    that could not be read is noted: the repository legs it drops may be readable."""
    try:
        ns = trunk_namespace_of(org, code_namespace)  # refuses until the registry is read
        if not ns:
            return ""
        verdict = await row_reach(org, ns, Role.VIEWER)
        if verdict is None:
            degradations.partial("identity", "repo_gate_unverified")
        return ns if verdict else ""
    except RegistryUnread as e:  # unread: closed, and no warning per request
        degradations.partial("identity", "repo_registry_unread", e)
        return ""
    except Exception as e:  # noqa: BLE001 — a gate that cannot check refuses
        degradations.partial("identity", "repo_gate_unchecked", e)
        # One line per scoped request while the grants read is down.
        log.warning("repository namespace gate failed (closed): %s", e)
        return ""


def repo_trunk(org: str, repo: str) -> tuple[str, str]:
    """(trunk code namespace, `repo:<id>` tag) of the repository `repo` names (owner/name
    or a remote URL), matched by owner/name (`repo_slug`) as code.repos matches a
    candidate, without its fork-to-upstream step; ("", "") when no repository configured
    in `org` is that one. It reads the configured snapshot: the caller refreshes it
    (`refresh_db_repos`) and gates."""
    from server.code.app.repos import repo_slug
    from server.code.domain.index.remote import repo_tag

    slug = repo_slug(repo)
    entries = [c for c in configured_repos() if slug and c.org == org and repo_slug(c.repo) == slug]
    if not entries:
        return "", ""
    # The entries that spell the repository as the first does; any of them may be the one
    # that names the remote.
    same = [c for c in entries if c.repo == entries[0].repo]
    tag = next((t for c in same if (t := repo_tag(c.git_remote or c.repo))), "")
    return trunk_namespace_of(org, entries[0].namespace), tag


def namespace_repo_tag(org: str, namespace: str) -> str:
    """`repo:<id>` of the repository configured for code namespace `namespace` in
    `org`, whichever of its branches that is; "" when none is, or the registry is
    unread (closed). The namespace's name is never read as a repository id."""
    from server.code.domain.index.remote import repo_tag

    try:
        cfg = repo_for_namespace(org, namespace)
    except RegistryUnread:
        return ""
    return repo_tag(cfg.git_remote or cfg.repo) if cfg is not None else ""


async def session_repo_tag(org: str, write_namespace: str) -> str:
    """The `repo:<id>` tag a `memory.set` into `write_namespace` of `org` takes from
    the request's code scope; "" adds none. The scope's org must be the write's. The
    scope must name a configured repository the caller may read, else nothing is added.
    Then a write into a configured code namespace takes that repository's tag, whatever
    repository the scope names; any other namespace takes the scope's repository's."""
    scope = current_code_scope()
    if not scope or scope[0] != org:
        return ""
    if not await readable_repo_namespace(org, scope[1]):
        return ""
    return namespace_repo_tag(org, write_namespace) or namespace_repo_tag(org, scope[1])


def repo_names(org: str) -> dict[str, tuple[str, str]]:
    """`repo:<id>` tag -> (owner/name, trunk code namespace) of each repository
    configured in `org`."""
    from server.code.app.repos import repo_slug
    from server.code.domain.index.remote import repo_tag

    names: dict[str, tuple[str, str]] = {}
    with derived_once():  # each entry is asked for its trunk
        for c in configured_repos():
            if c.org == org and (tag := repo_tag(c.git_remote or c.repo)):
                name = repo_slug(c.repo) or c.repo
                names.setdefault(tag, (name, trunk_namespace_of(org, c.namespace)))
    return names


async def repo_namespace_in_scope(org: str) -> str:
    """The trunk code namespace of the repository the request's code scope
    names, when it is in `org` and the caller may read it; "" otherwise. The
    one gate for `loom_search`'s repository legs (documents and decisions)."""
    scope = current_code_scope()
    if not scope or scope[0] != org:
        return ""
    return await readable_repo_namespace(org, scope[1])
