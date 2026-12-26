"""A search reads only the namespaces the one fan-out path resolves.

Every narrowing of what a caller reads (a bot's ceiling, a delegation's person, the
person's live grants) applies in `server.auth.context.resolve_my_namespaces`, which the
fan-out (`server.auth.fanout`) reads, or in the per-namespace read check behind
`server.knowledge.app.readable` and the tracker's read gate. A search module that asked
another resolver for its namespaces would read past those narrowings, so this test holds
the search modules, those of `loom_search` at any depth, to the names `RESOLVERS` allows of
each module that resolves namespaces, and fails on any other name they take from one or
on a relative import."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SEARCH_MODULES = (
    *sorted((ROOT / "server/memory/app/loom_search").rglob("*.py")),
    ROOT / "server/knowledge/app/knowledge_search.py",
)
# Each module that resolves which namespaces a caller reads, and the names a search may
# take from it.
RESOLVERS: dict[str, frozenset[str]] = {
    "server.auth.authz": frozenset(),
    # who asks: no namespace is resolved
    "server.auth.context": frozenset({"current_auth", "principal_of"}),
    # the fan-out of a search, the shapes it answers in, and the set a request named
    "server.auth.fanout": frozenset(
        {
            "namespaces_to_search",
            "fanout_to_search",
            "resolve_fanout",
            "named_scope",
            "Split",
            "AudienceCut",
        }
    ),
    # what the bound reach narrowed and how many namespaces it withheld for their label,
    # and the audience a next call names again: no namespace is resolved
    "server.auth.reach": frozenset(
        {"audience_cut", "narrowed", "withheld_namespaces", "withheld_counts", "sent_argument"}
    ),
    # the collection tree, whose members a search reads through `readable_subset`
    "server.auth.sharing": frozenset({"tree", "is_collection"}),
    # the names a request lists, each checked as a read
    "server.knowledge.app.readable": frozenset(
        {"readable_namespaces", "readable_subset", "readable_named"}
    ),
    # the tracker namespaces, each gated through the read check (`row_reach`)
    "server.tracker.app.dupcheck_fanout": frozenset({"readable_tracker_namespaces"}),
}


# The packages above a resolver module, which an import can bind and read it through
# (`from server import auth`, then `auth.context`).
PACKAGES = frozenset(
    name.rsplit(".", depth)[0] for name in RESOLVERS for depth in range(1, name.count(".") + 1)
)


def resolver_calls(source: str) -> list[tuple[int, str]]:
    """Each `(line, module.name)` the source takes from a resolver module beyond what
    `RESOLVERS` allows of it: a name it imports from one, or an attribute it reads on one
    through any name an import binds to it or to a package above it
    (`from server.auth import context` then `context.resolve_my_namespaces`,
    `import server.auth` then `server.auth.context.resolve_my_namespaces`). A relative
    import names its module by where the file sits, which this does not resolve, so each
    one is reported, whatever it imports."""
    tree = ast.parse(source)
    bound: dict[str, str] = {}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            found.append((node.lineno, f"{'.' * node.level}{node.module or ''} (relative)"))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                name = f"{module}.{alias.name}"
                if name in RESOLVERS or name in PACKAGES:
                    bound[alias.asname or alias.name] = name
                elif module in RESOLVERS and alias.name not in RESOLVERS[module]:
                    found.append((node.lineno, name))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import a.b as m` binds `m` to `a.b`; `import a.b` binds `a` to `a`.
                local = alias.asname or alias.name.split(".")[0]
                name = alias.name if alias.asname else local
                if name in RESOLVERS or name in PACKAGES:
                    bound[local] = name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        head, _, rest = ast.unparse(node.value).partition(".")
        if head not in bound:
            continue
        module = f"{bound[head]}.{rest}" if rest else bound[head]
        if module in RESOLVERS and node.attr not in RESOLVERS[module]:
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


def test_a_relative_import_is_reported_whatever_it_imports() -> None:
    seeded = """
from . import fanout
from ...auth.context import current_auth
from server.auth.context import current_auth
"""
    assert resolver_calls(seeded) == [(2, ". (relative)"), (3, "...auth.context (relative)")]


def test_the_search_modules_exist() -> None:
    """Fails when a module moved and the guard reads nothing."""
    assert all(path.is_file() for path in SEARCH_MODULES)
    assert len(SEARCH_MODULES) > 2


def test_another_resolver_is_found_in_every_spelling() -> None:
    """A name is allowed of its own module alone: `tree` of `sharing`, not of `fanout`."""
    seeded = """
from server.auth.context import current_auth, resolve_my_namespaces
from server.auth import context, fanout as f, reach, sharing
from server import auth
import server.auth
import server.auth.authz as authz
from server.knowledge.app.readable import readable_named
from server.tracker.app.dupcheck_fanout import readable_tracker_namespaces


async def leg(org, token):
    current_auth()
    await readable_named(org, "n", [])
    await f.namespaces_to_search(org, "n", "all_mine")
    await readable_tracker_namespaces(org, "", [], 8)
    (await sharing.tree(org)).below("n")
    reach.narrowed()
    await auth.fanout.resolve_fanout(org, "n", "all_mine")
    await server.knowledge.app.readable.readable_subset(org, [])
    await context.readable_collections(org)
    await authz.accessible_namespaces(org)
    await sharing.readable(token, org)
    await reach.audience_namespaces(org, None)
    await f.tree(org)
    await auth.context.resolve_my_namespaces(org)
    await server.auth.context.resolve_my_namespaces(org)
    return await resolve_my_namespaces(org)
"""
    assert resolver_calls(seeded) == [
        (2, "server.auth.context.resolve_my_namespaces"),
        (20, "server.auth.context.readable_collections"),
        (21, "server.auth.authz.accessible_namespaces"),
        (22, "server.auth.sharing.readable"),
        (23, "server.auth.reach.audience_namespaces"),
        (24, "server.auth.fanout.tree"),
        (25, "server.auth.context.resolve_my_namespaces"),
        (26, "server.auth.context.resolve_my_namespaces"),
    ]
