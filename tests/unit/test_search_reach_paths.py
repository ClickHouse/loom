"""A search reads only the namespaces the one fan-out path resolves.

Every narrowing of what a caller reads (a bot's ceiling, a delegation's person, the
person's live grants) applies in `server.auth.context.resolve_my_namespaces`, which the
fan-out (`server.auth.fanout`) reads, or in the per-namespace read check behind
`server.knowledge.app.readable`. A search module that asked another resolver for its
namespaces would read past those narrowings, so this test holds the search modules to
the resolvers below and fails on any other name they take from a module that resolves
namespaces."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SEARCH_MODULES = (
    *sorted((ROOT / "server/memory/app/loom_search").glob("*.py")),
    ROOT / "server/knowledge/app/knowledge_search.py",
)
# The modules that resolve which namespaces a caller reads.
RESOLVER_MODULES = frozenset(
    {
        "server.auth.authz",
        "server.auth.context",
        "server.auth.fanout",
        "server.knowledge.app.readable",
    }
)
ALLOWED = frozenset(
    {
        # the fan-out of a search, and the set a request named
        "namespaces_to_search",
        "resolve_fanout",
        "named_scope",
        # the names a request lists, each checked as a read
        "readable_namespaces",
        "readable_subset",
        "readable_named",
        # who asks: no namespace is resolved
        "current_auth",
        "principal_of",
    }
)


def resolver_calls(source: str) -> list[tuple[int, str]]:
    """Each `(line, module.name)` the source takes from a resolver module beyond
    `ALLOWED`: a name it imports from one, or an attribute it reads on a module alias of
    one (`from server.auth import context` then `context.resolve_my_namespaces`)."""
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                if f"{module}.{alias.name}" in RESOLVER_MODULES:
                    aliases[alias.asname or alias.name] = f"{module}.{alias.name}"
                elif module in RESOLVER_MODULES and alias.name not in ALLOWED:
                    found.append((node.lineno, f"{module}.{alias.name}"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in RESOLVER_MODULES:
                    aliases[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        owner = ast.unparse(node.value)
        if owner in aliases and node.attr not in ALLOWED:
            found.append((node.lineno, f"{aliases[owner]}.{node.attr}"))
    return sorted(found)


def test_the_search_modules_resolve_namespaces_through_the_fanout_alone() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{line}: {name}"
        for path in SEARCH_MODULES
        for line, name in resolver_calls(path.read_text())
    ]
    assert offenders == [], (
        "A search resolves its namespaces through `namespaces_to_search`, "
        "`resolve_fanout` or `server.knowledge.app.readable`; fix the fan-out "
        "(`server/auth/fanout.py`) instead of resolving them here:\n" + "\n".join(offenders)
    )


def test_the_search_modules_exist() -> None:
    """Fails when a module moved and the guard reads nothing."""
    assert all(path.is_file() for path in SEARCH_MODULES)
    assert len(SEARCH_MODULES) > 2


def test_another_resolver_is_found_in_every_spelling() -> None:
    seeded = """
from server.auth.context import current_auth, resolve_my_namespaces
from server.auth import context, fanout as f
import server.auth.authz as authz
from server.knowledge.app.readable import readable_named


async def leg(org):
    current_auth()
    await readable_named(org, "n", [])
    await f.namespaces_to_search(org, "n", "all_mine")
    await context.readable_collections(org)
    await authz.accessible_namespaces(org)
    return await resolve_my_namespaces(org)
"""
    assert resolver_calls(seeded) == [
        (2, "server.auth.context.resolve_my_namespaces"),
        (12, "server.auth.context.readable_collections"),
        (13, "server.auth.authz.accessible_namespaces"),
    ]
