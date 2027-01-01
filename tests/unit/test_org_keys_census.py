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
# The dotted path of each setter, and the key it sets.
SETTER_PATHS = {
    "server.core.tenant_pool.set_key": TENANT,
    "server.core.ch.set_quota_key": QUOTA,
    "server.core.ch.quota_key_var.set": QUOTA,
}
# `set_quota_key` is the setter: it sets `quota_key_var`.
SETTERS = frozenset({("server/core/ch.py", "set_quota_key")})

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


def _imports(tree: ast.Module, rel: str) -> dict[str, str]:
    """Each name the module's imports bind, at any depth, and the dotted path it stands for:
    a relative import is resolved against the module's package."""
    package = rel.removesuffix(".py").split("/")[:-1]
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            source = ".".join([*base, *([node.module] if node.module else [])])
            for alias in node.names:
                bound[alias.asname or alias.name] = f"{source}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bound[alias.asname] = alias.name
                else:  # `import a.b` binds `a`
                    head = alias.name.split(".")[0]
                    bound[head] = head
    return bound


def _dotted(node: ast.AST) -> str:
    """`a.b.c` for a chain of names, '' for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (head := _dotted(node.value)):
        return f"{head}.{node.attr}"
    return ""


def _keys_set_in(source: str, rel: str) -> dict[tuple[str, str], frozenset[str]]:
    """Each function of the module at `rel` that names a setter, called or passed
    (`ctx.run(setter, ...)`), and the keys it sets. A name no import binds is the module's
    own."""
    if not any(word in source for word in ("set_key", "set_quota_key", "quota_key_var")):
        return {}  # every path to a setter names one of these, so such a file sets no key
    tree = ast.parse(source, filename=rel)
    bound = _imports(tree, rel)
    module = rel.removesuffix(".py").replace("/", ".")
    found: dict[tuple[str, str], set[str]] = {}

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = function
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name
            if isinstance(child, ast.Name | ast.Attribute) and (named := _dotted(child)):
                head, _, rest = named.partition(".")
                path = ".".join(filter(None, (bound.get(head, f"{module}.{head}"), rest)))
                if (key := SETTER_PATHS.get(path)) is not None:
                    found.setdefault((rel, inner), set()).add(key)
            visit(child, inner)

    visit(tree, "<module>")
    return {site: frozenset(keys) for site, keys in found.items()}


@cache
def _sites() -> dict[tuple[str, str], frozenset[str]]:
    """Each (file, function) under server/ that sets a key by hand, and the keys it sets."""
    found: dict[tuple[str, str], frozenset[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        found.update(_keys_set_in(path.read_text(), path.relative_to(ROOT).as_posix()))
    return found


def _by_hand() -> dict[tuple[str, str], frozenset[str]]:
    return {site: keys for site, keys in _sites().items() if site != HELPER and site not in SETTERS}


_FORMS = """
import server.core.ch
import server.core.tenant_pool as tp
from server import core
from server.core import ch as ch_mod
from server.core.ch import quota_key_var, set_quota_key as quota
from . import tenant_pool as pool
from .tenant_pool import set_key


def plain(org): set_key(org)
def relative(org): pool.set_key(org)
def aliased(org): tp.set_key(org)
def package(org): core.tenant_pool.set_key(org)
def renamed(key): quota(key)
def full(key): server.core.ch.set_quota_key(key)
def var(key): ch_mod.quota_key_var.set(key)
def passed(ctx, key): ctx.run(quota_key_var.set, key)
def reads(): return pool.current_key(), quota_key_var.get(), core.ch.set_query_tag("t")
"""


def test_a_setter_is_found_through_every_import_form() -> None:
    rel = "server/core/forms.py"
    assert _keys_set_in(_FORMS, rel) == {
        (rel, "plain"): {TENANT},
        (rel, "relative"): {TENANT},
        (rel, "aliased"): {TENANT},
        (rel, "package"): {TENANT},
        (rel, "renamed"): {QUOTA},
        (rel, "full"): {QUOTA},
        (rel, "var"): {QUOTA},
        (rel, "passed"): {QUOTA},
    }
    deeper = "server/memory/app/forms.py"
    source = "from ...core import tenant_pool\ndef up(org): tenant_pool.set_key(org)\n"
    assert _keys_set_in(source, deeper) == {(deeper, "up"): {TENANT}}
    own = "def set_key(org): ...\ndef local(org): set_key(org)\n"
    assert _keys_set_in(own, "server/memory/app/forms.py") == {}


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
