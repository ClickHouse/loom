"""Outside `server.auth.context.set_org_keys`, no function under server/ sets the tenant
key or the ClickHouse quota key by hand unless it is listed here with the keys it sets and
why.

A read or task of one org's data that no request holds is the org's work twice over: its
statements send the quota key the org's callers share (`org_quota_key`), so ClickHouse and
the cost rollup charge the org, and its units of the per-process pools count under the
org's key in their tenant reserve (`tenant_pool.set_key`)
(docs/architecture/failure-and-recovery.md#tenant-reserve). `set_org_keys` sets both. A
function that set one of them alone would be charged or pooled under another tenant: the
caller that started it, or `-`. A function that sets both by hand fails here too, and calls
`set_org_keys` instead. The list holds (file, function) pairs and the keys each sets, so a
listed function that starts setting the other key fails as well.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

TENANT = "tenant"
QUOTA = "quota"
HELPER = ("server/auth/context.py", "set_org_keys")
# The setters themselves.
SETTERS = frozenset(
    {("server/core/tenant_pool.py", "set_key"), ("server/core/ch.py", "set_quota_key")}
)

_CALLERS_QUOTA = "the caller's own quota key, `<org>:<subject>` (`quota_key_for`)"
_FOR_ORG = (
    "the org's work, named as a job's (`customer.for_org`): the org's quota key under the "
    "Postgres authority and none under ClickHouse alone, where a quota key would split the "
    "async inserts of different orgs into parts of their own"
)
_SHARD_BATCH = (
    "runs on content shards and sends no quota key, as a writer's batch sends none: a shard "
    "meters a select with one as that org's search CPU"
)

# (file, function) -> (the keys it sets, why it sets them by hand)
LISTED: dict[tuple[str, str], tuple[frozenset[str], str]] = {
    ("server/auth/bearer.py", "verify_bearer"): (
        frozenset({QUOTA}),
        f"a verified token: {_CALLERS_QUOTA}; its tenant key is its request's tenant slot",
    ),
    ("server/auth/context.py", "set_current_auth"): (
        frozenset({QUOTA}),
        f"a request's caller: {_CALLERS_QUOTA}; its tenant key is its request's tenant slot",
    ),
    ("server/code/app/index_status.py", "_compute_repo_status"): (
        frozenset({QUOTA}),
        "runs in `shared_context()`, a copy of a request of the repository's org, which "
        "holds that org's tenant key; its status slot counts under the org by name",
    ),
    ("server/core/background.py", "callers_keys"): (
        frozenset({TENANT, QUOTA}),
        "copies the caller's tenant and quota keys into a task, which may be no org's",
    ),
    ("server/core/ch.py", "without_quota_key"): (
        frozenset({QUOTA}),
        "clears the quota key of a write of Loom's own that every caller's requests send",
    ),
    ("server/core/tenant_slots.py", "hold"): (
        frozenset({TENANT}),
        "a request's tenant slot; its caller's quota key is the token's (`set_current_auth`)",
    ),
    ("server/core/tenant_slots.py", "hold_until_answered"): (
        frozenset({TENANT}),
        "a request's held slot; its caller's quota key is the token's (`set_current_auth`)",
    ),
    ("server/insights/app/compliance_routes.py", "compliance_pack"): (
        frozenset({TENANT}),
        "a route that holds no tenant slot: its quota key is its org admin's "
        "(`set_current_auth`), as a call's is",
    ),
    ("server/knowledge/app/catalog_probe.py", "_run_noted"): (frozenset({TENANT}), _FOR_ORG),
    ("server/knowledge/app/catalog_section.py", "_refresh_noted"): (
        frozenset({TENANT}),
        _FOR_ORG,
    ),
    ("server/knowledge/app/content_quotas.py", "_refresh"): (frozenset({TENANT}), _SHARD_BATCH),
    ("server/knowledge/app/org_lists.py", "run"): (frozenset({TENANT}), _SHARD_BATCH),
    ("server/knowledge/app/vector_training.py", "run"): (frozenset({TENANT}), _SHARD_BATCH),
    ("server/live/app/cards.py", "_refresh_soon"): (frozenset({TENANT}), _FOR_ORG),
    ("server/llm/customer.py", "attributed"): (
        frozenset({QUOTA}),
        "names a job's org for the cost rollup under the Postgres authority, unless a "
        "request's own key is set; the tenant key is its caller's, the org's for the work "
        "listed here with `customer.for_org`",
    ),
    ("server/memory/app/graph_settle.py", "_settle_owed"): (frozenset({TENANT}), _FOR_ORG),
    ("server/transport/mcp.py", "_session_end"): (
        frozenset({TENANT}),
        "`DELETE /mcp`, which holds no tenant slot: its quota key is its token's "
        "(`set_current_auth`), as a tool call's is",
    ),
    ("server/transport/mcp_runs.py", "_begin"): (
        frozenset({QUOTA}),
        "puts back the call's quota key that `set_current_auth` replaced; the task holds the "
        "call's tenant key (`background.callers_keys`)",
    ),
}


class _Names:
    """What a module binds to the key setters, by any import form, at any depth."""

    def __init__(self, tree: ast.Module, rel: str) -> None:
        self.tenant_modules = {"server.core.tenant_pool"}
        self.ch_modules = {"server.core.ch"}
        self.tenant_setters: set[str] = set()
        self.quota_setters: set[str] = set()
        self.quota_vars = {"quota_key_var"} if rel == "server/core/ch.py" else set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    self._bind(f"{node.module}.{alias.name}", alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self._bind(alias.name, alias.asname or alias.name)

    def _bind(self, target: str, name: str) -> None:
        bound = {
            "server.core.tenant_pool": self.tenant_modules,
            "server.core.ch": self.ch_modules,
            "server.core.tenant_pool.set_key": self.tenant_setters,
            "server.core.ch.set_quota_key": self.quota_setters,
            "server.core.ch.quota_key_var": self.quota_vars,
        }.get(target)
        if bound is not None:
            bound.add(name)

    def keys_of(self, node: ast.AST, rel: str) -> set[str]:
        """The keys `node` names a setter of, called or passed (`ctx.run(setter, ...)`)."""
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in self.tenant_setters:
                return {TENANT}
            return {QUOTA} if node.id in self.quota_setters else set()
        if not isinstance(node, ast.Attribute):
            return set()
        owner = _dotted(node.value)
        if node.attr == "set_key" and owner in self.tenant_modules:
            return {TENANT}
        if node.attr == "set_quota_key" and owner in self.ch_modules:
            return {QUOTA}
        if node.attr == "set" and (
            owner in self.quota_vars or owner in {f"{m}.quota_key_var" for m in self.ch_modules}
        ):
            return {QUOTA}
        if node.attr == "set" and rel == "server/core/tenant_pool.py" and owner == "_KEY":
            return {TENANT}
        return set()


def _dotted(node: ast.AST) -> str:
    """`a.b.c` for a chain of names, '' for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (head := _dotted(node.value)):
        return f"{head}.{node.attr}"
    return ""


def _keys_set_in(path: Path) -> dict[tuple[str, str], frozenset[str]]:
    rel = path.relative_to(ROOT).as_posix()
    source = path.read_text()
    if not any(word in source for word in ("set_key", "set_quota_key", "quota_key_var")):
        return {}  # a setter is named where it is used, so a file that never names one is skipped
    tree = ast.parse(source, filename=str(path))
    names = _Names(tree, rel)
    found: dict[tuple[str, str], set[str]] = {}

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = function
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name
            if keys := names.keys_of(child, rel):
                found.setdefault((rel, inner), set()).update(keys)
            visit(child, inner)

    visit(tree, "<module>")
    return {site: frozenset(keys) for site, keys in found.items()}


@cache
def _sites() -> dict[tuple[str, str], frozenset[str]]:
    """Each (file, function) under server/ that sets a key by hand, and the keys it sets."""
    found: dict[tuple[str, str], frozenset[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        found.update(_keys_set_in(path))
    return found


def _by_hand() -> dict[tuple[str, str], frozenset[str]]:
    return {site: keys for site, keys in _sites().items() if site != HELPER and site not in SETTERS}


def test_the_helper_sets_both_keys() -> None:
    assert _sites().get(HELPER) == frozenset({TENANT, QUOTA})


def test_no_unlisted_function_sets_a_key_by_hand() -> None:
    unlisted = {site: keys for site, keys in _by_hand().items() if site not in LISTED}
    both = sorted(site for site, keys in unlisted.items() if keys == {TENANT, QUOTA})
    one = sorted((site, next(iter(keys))) for site, keys in unlisted.items() if len(keys) == 1)
    assert not both and not one, (
        "an org's shared work sets both of its keys through "
        "server.auth.context.set_org_keys(org).\n"
        + "".join(f"sets both keys by hand: {f}: {fn}\n" for f, fn in both)
        + "".join(
            f"sets the {key} key without the {QUOTA if key == TENANT else TENANT} key: {f}: {fn}\n"
            for (f, fn), key in one
        )
        + "Call set_org_keys, or list a function that sets one key on purpose in LISTED "
        "with why."
    )


def test_each_listed_function_sets_the_keys_it_is_listed_with() -> None:
    by_hand = _by_hand()
    wrong = sorted(
        f"{f}: {fn}: listed with {sorted(keys)}, sets {sorted(by_hand.get((f, fn), ()))}"
        for (f, fn), (keys, _) in LISTED.items()
        if by_hand.get((f, fn)) != keys
    )
    assert not wrong, "update or delete these entries of LISTED:\n" + "\n".join(wrong)


def test_each_listed_function_says_why() -> None:
    assert all(reason.strip() for _, reason in LISTED.values())
