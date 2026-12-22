"""A search reads only the namespaces the one fan-out path resolves.

Every narrowing of what a caller reads (a bot's ceiling, a delegation's person, the
person's live grants) applies in `server.auth.context.resolve_my_namespaces`, which the
fan-out (`server.auth.fanout`) reads, or in the per-namespace read check behind
`server.knowledge.app.readable` and the tracker's read gate. A search module that asked
another resolver for its namespaces would read past those narrowings, so this test holds
the search modules to the names `RESOLVERS` allows of each module that resolves
namespaces, and fails on any other name they take from one."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SEARCH_MODULES = (
    *sorted((ROOT / "server/memory/app/loom_search").glob("*.py")),
    ROOT / "server/knowledge/app/knowledge_search.py",
)
# Each module that resolves which namespaces a caller reads, and the names a search may
# take from it.
RESOLVERS: dict[str, frozenset[str]] = {
    "server.auth.authz": frozenset(),
    # who asks: no namespace is resolved
    "server.auth.context": frozenset({"current_auth", "principal_of"}),
    # the fan-out of a search, and the set a request named
    "server.auth.fanout": frozenset({"namespaces_to_search", "resolve_fanout", "named_scope"}),
    # whether the bound reach narrowed the answer: no namespace is resolved
    "server.auth.reach": frozenset({"audience_cut", "narrowed"}),
    # the collection tree, whose members a search reads through `readable_subset`
    "server.auth.sharing": frozenset({"tree", "is_collection"}),
    # the names a request lists, each checked as a read
    "server.knowledge.app.readable": frozenset(
        {"readable_namespaces", "readable_subset", "readable_named"}
    ),
    # the tracker namespaces, each gated through the read check (`row_reach`)
    "server.tracker.app.dupcheck_fanout": frozenset({"readable_tracker_namespaces"}),
}


def resolver_calls(source: str) -> list[tuple[int, str]]:
    """Each `(line, module.name)` the source takes from a resolver module beyond what
    `RESOLVERS` allows of it: a name it imports from one, or an attribute it reads on a
    module alias of one (`from server.auth import context` then
    `context.resolve_my_namespaces`)."""
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                if f"{module}.{alias.name}" in RESOLVERS:
                    aliases[alias.asname or alias.name] = f"{module}.{alias.name}"
                elif module in RESOLVERS and alias.name not in RESOLVERS[module]:
                    found.append((node.lineno, f"{module}.{alias.name}"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in RESOLVERS:
                    aliases[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        module = aliases.get(ast.unparse(node.value))
        if module and node.attr not in RESOLVERS[module]:
            found.append((node.lineno, f"{module}.{node.attr}"))
    return sorted(found)


def test_the_search_modules_resolve_namespaces_through_the_fanout_alone() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{line}: {name}"
        for path in SEARCH_MODULES
        for line, name in resolver_calls(path.read_text())
    ]
    assert offenders == [], (
        "A search resolves its namespaces through the names `RESOLVERS` allows; fix the "
        "fan-out (`server/auth/fanout.py`) instead of resolving them here:\n" + "\n".join(offenders)
    )


def test_the_search_modules_exist() -> None:
    """Fails when a module moved and the guard reads nothing."""
    assert all(path.is_file() for path in SEARCH_MODULES)
    assert len(SEARCH_MODULES) > 2


def test_another_resolver_is_found_in_every_spelling() -> None:
    """A name is allowed of its own module alone: `tree` of `sharing`, not of `fanout`."""
    seeded = """
from server.auth.context import current_auth, resolve_my_namespaces
from server.auth import context, fanout as f, reach, sharing
import server.auth.authz as authz
from server.knowledge.app.readable import readable_named
from server.tracker.app.dupcheck_fanout import readable_tracker_namespaces


async def leg(org, auth):
    current_auth()
    await readable_named(org, "n", [])
    await f.namespaces_to_search(org, "n", "all_mine")
    await readable_tracker_namespaces(org, "", [], 8)
    (await sharing.tree(org)).below("n")
    reach.narrowed()
    await context.readable_collections(org)
    await authz.accessible_namespaces(org)
    await sharing.readable(auth, org)
    await reach.audience_namespaces(org, None)
    await f.tree(org)
    return await resolve_my_namespaces(org)
"""
    assert resolver_calls(seeded) == [
        (2, "server.auth.context.resolve_my_namespaces"),
        (16, "server.auth.context.readable_collections"),
        (17, "server.auth.authz.accessible_namespaces"),
        (18, "server.auth.sharing.readable"),
        (19, "server.auth.reach.audience_namespaces"),
        (20, "server.auth.fanout.tree"),
    ]
