"""Virtual dispatch and member folding for the graph walks: the base declarations
and overrides a method seed stands for, whether the namespace's compiler tier carries
`overrides` edges (process cache), and a class seed folded to its members.
"""

from __future__ import annotations

from typing import Any

from server.code.app.candidates import overrides_of
from server.code.app.symbol.resolve import walk_ids
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.name_scope import SCRIPT, qualified_name_class
from server.code.store.index import CodeRepo
from server.core.ch import shared_work
from server.core.errors import caller_text
from server.core.ttl_cache import TtlCache
from server.observability import degradations


async def _widen_dispatch(
    repo: CodeRepo,
    org: str,
    ns: str,
    *,
    seed_ids: list[str],
    dispatch_rows: list[dict[str, Any]],
    dispatch: list[dict[str, str]],
    note: str,
) -> tuple[dict[str, str], list[str], list[dict[str, str]], str]:
    """`include_ambiguous`: the compiler tier's overrides of the seeds (and of the base
    declarations dispatch already added) join the seeds as `overridden_by`; every
    dispatch seed maps to the `via_override` its edges will carry. Returns (via_for,
    seed_ids, dispatch, note)."""

    via_for = {str(r["symbol_id"]): str(r["qualified_name"]) for r in dispatch_rows}
    overrides, capped = await overrides_of(repo, org, ns, seed_ids)
    for r in overrides:
        via_for[str(r["symbol_id"])] = str(r["qualified_name"])
    if overrides:
        dispatch = [
            *dispatch,
            *({"symbol": r["qualified_name"], "via": r["via"]} for r in overrides),
        ]
        seed_ids = list(dict.fromkeys([*seed_ids, *(str(r["symbol_id"]) for r in overrides)]))
        widen = (
            f"callers of {len(overrides)} override(s) of the seed are included, tagged via_override"
            + (f" (first {len(overrides)} of more; the rest are not walked)" if capped else "")
        )
        note = f"{note}; {widen}" if note else widen
    return via_for, seed_ids, dispatch, note


def _class_scoped(seeds: list[dict[str, Any]]) -> bool:
    return any(
        _in_class_scope(str(r.get("qualified_name") or ""))
        and r.get("kind") in (None, "method", "function")
        for r in seeds
    )


def _in_class_scope(qualified_name: str) -> bool:
    """A name scoped by something that can hold an override. A function of a script
    module (`pkg.mod::helper`, `source.core.ky::ky`) is scoped by the module alone, a
    dotted scope no class carries, so it has no base to override. A member that names
    its class (Java `src.main.Widget::Widget.run`, Ruby `lib.widget::Widget#run`) is
    class-scoped whatever the row's kind, and so is a name with a second `::`. The
    ordinal the TypeScript tier appends to a colliding name (`ky#2`) is not part of
    the member, so a repeated top-level function reads as the bare name."""
    scope, sep, member = qualified_name.rpartition("::")
    if not sep:
        return False
    member = unnumbered(member)
    if "." in member or "#" in member or "::" in scope:
        return True
    return qualified_name_class(qualified_name) != SCRIPT


async def _dispatch_missing(
    repo: CodeRepo,
    org: str,
    ns: str,
    seeds: list[dict[str, Any]],
    dispatch_rows: list[dict[str, Any]],
    *,
    attempted: bool,
) -> bool:
    """A method seed whose base declaration could not be resolved, in a
    namespace whose compiler tier carries no `overrides` relationships:
    the seed MAY be an override whose call sites bind elsewhere. Where the
    compiler tier has relationships, "no overrides edge" is the answer."""
    if dispatch_rows or not _class_scoped(seeds):
        return False
    if not attempted:
        return True
    return not await _namespace_has_override_edges(repo, org, ns)


# (has live `overrides` edges, the failed read's kind or "")
_OVR_CACHE: TtlCache[tuple[str, str], tuple[bool, str]] = TtlCache(
    3600.0, name="code.override_probe"
)
# How long a namespace probe's answer is kept when it is a read error or "no live edge".
PROBE_ERROR_TTL_S = 30.0


_PARTIAL_RELATIONSHIP_SUFFIXES = (
    ".go",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".py",
    ".java",
    ".kt",
    ".rs",
    ".cs",
    ".swift",
    ".php",
)


def _partial_relationships(path: str) -> bool:
    """A seed whose compiler tier records override / implementation relationships only
    partially (scip-go: standard-library interfaces; scip-typescript: transitive bases;
    the Python and Rust producers: none) or not at all (C#, Swift and PHP, which have no
    compiler tier) keeps the fast-tier hierarchy walk."""
    return path.endswith(_PARTIAL_RELATIONSHIP_SUFFIXES)


async def _namespace_has_override_edges(repo: CodeRepo, org: str, ns: str) -> bool:
    """Cached per namespace: does the compiler tier carry live `overrides` edges at
    all? A `True` is kept for the cache's TTL (1h). A `False` is kept only
    `PROBE_ERROR_TTL_S`, because the compiler tier can write edges after it and nothing
    clears the cache then; the next probe after that reads again. A query error fails
    closed to False so the heuristics stay on, is kept the same time, and is named in
    `degraded` on every answer that serves it. The probe is every request's, so it runs
    outside a best-effort block."""
    hit = _OVR_CACHE.get((org, ns))
    if hit is None:
        try:
            with shared_work():
                hit = (await repo.has_live_scip_override_edges(org, ns), "")
        except Exception as e:  # noqa: BLE001 — fail closed to False: the heuristics stay on
            hit = (False, caller_text(e))
        _OVR_CACHE.put((org, ns), hit, ttl_s=None if hit[0] else PROBE_ERROR_TTL_S)
    if hit[1]:
        degradations.partial("code_index", "override_coverage_unread", hit[1])
    return hit[0]


# Seed kinds whose direct members' callers count as the seed's callers (a class or trait
# is used through its methods, a Swift extension through the ones it adds). Distinct from
# the large-container outline set (`outline._OUTLINE_CONTAINER_KINDS`).
_MEMBER_FOLD_KINDS = frozenset(
    {"class", "interface", "struct", "trait", "namespace", "module", "enum", "type_extension"}
)


async def _fold_members(
    repo: CodeRepo,
    org: str,
    ns: str,
    seeds: list[dict[str, Any]],
    seed_ids: list[str],
    note: str,
) -> tuple[dict[str, str], list[str], str]:
    """Join the members of every container seed to the walk. Returns (owner qualified
    name per member id, widened seed ids, note)."""
    member_rows = await _member_seeds(repo, org, ns, seeds)
    if not member_rows:
        return {}, seed_ids, note
    owners = {str(r["qualified_name"]): str(r["qualified_name"]) for r in seeds}
    via_member = {
        str(r["symbol_id"]): str(r["qualified_name"]).rsplit("::", 1)[0] for r in member_rows
    }
    via_member = {k: owners.get(v, v) for k, v in via_member.items()}
    fold_note = (
        f"seed is a container; callers of {len(member_rows)} member(s) are included, "
        "tagged via: member"
    )
    return (
        via_member,
        list(dict.fromkeys([*seed_ids, *via_member])),
        f"{note}; {fold_note}" if note else fold_note,
    )


async def _member_seeds(
    repo: CodeRepo, org: str, ns: str, seeds: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The direct members of every container seed: a class is used through its methods,
    so their callers are its callers. Empty for a function seed, whose payload is
    unchanged."""

    containers = [
        str(r["qualified_name"]) for r in seeds if str(r.get("kind", "")) in _MEMBER_FOLD_KINDS
    ]
    if not containers:
        return []
    return await repo.members_of(org, ns, list(dict.fromkeys(containers)))


async def _dispatch_seeds(
    repo: CodeRepo, org: str, ns: str, seeds: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Base declarations an override's call sites actually bind to.

    Indexed `overrides` edges identify the base directly. Otherwise, walk
    `inherits` edges from the seed's class up to three hops and resolve the
    method on those bases. A shared name or signature on an unrelated class
    is not evidence of virtual dispatch. Each row carries `via` (overrides |
    inherits). Free functions and seeds without a class scope return []."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    exact_for: set[str] = set()  # qualified names already resolved via an overrides edge
    for s in seeds:
        q = str(s.get("qualified_name") or "")
        if "::" not in q or s.get("kind") not in (None, "method", "function"):
            continue
        if q in exact_for:
            continue  # the tree-sitter row of a symbol the compiler row already resolved
        cls, method = q.rsplit("::", 1)
        # 0. exact: `overrides` edges from the compiler index (scip-clang
        #    relationships). When present they are authoritative and the
        #    hierarchy walk below is skipped for this seed.
        try:
            # an overload's lent compiler ids hold the compiler tier's overrides edges
            ids = walk_ids(s)
            ov = await repo.edges_for_symbols(
                org, ns, ids, direction="callees", edge_kinds=["overrides"], limit=10 * len(ids)
            )
        except Exception as err:  # noqa: BLE001 — the walk goes on without the exact edges
            degradations.partial("code_index", "override_edges_unread", err)
            ov = []
        exact = False
        for e in ov:
            sid = str(e["to_symbol_id"])
            if sid not in seen and str(e["to_qualified_name"]) != q:
                seen.add(sid)
                out.append(
                    {
                        "symbol_id": sid,
                        "qualified_name": str(e["to_qualified_name"]),
                        "path": str(e.get("path") or ""),
                        "via": "overrides",
                    }
                )
                exact = True
        if exact:
            exact_for.add(q)
            continue
        # Once the compiler tier carries `overrides` edges for this namespace, "no
        # overrides edge" is the answer, not a gap: skip the hierarchy walk.
        # The walk remains for namespaces whose producer emits no relationships.
        # scip-go's relationships name the standard library's interfaces (fmt.Stringer,
        # sql.Scanner) and few of the repository's own, so for the languages whose compiler
        # tier is known to be partial the bounded hierarchy walk (rung 1: the seed's type →
        # `inherits` → `Base::method`, three keyed reads) still runs.
        has_overrides = await _namespace_has_override_edges(repo, org, ns)
        if has_overrides and not _partial_relationships(str(s.get("path") or "")):
            continue
        # The seed class must reach each candidate base through indexed inheritance.
        bases: list[str] = []
        try:
            # a Swift extension holds the conformances of the methods it adds, and a Swift
            # enum conforms to protocols as a struct does. The read sorts by span before its
            # limit, which covers a type and its extensions in the file, the smallest too.
            cls_rows = await repo.symbols_by_name(org, ns, cls, limit=16)
            frontier = [
                str(r["symbol_id"])
                for r in cls_rows
                if r.get("kind") in ("class", "struct", "enum", "type_extension")
            ]
            for _ in range(3):
                if not frontier:
                    break
                edges = await repo.edges_for_symbols(
                    org,
                    ns,
                    frontier,
                    direction="callees",
                    edge_kinds=["inherits"],
                    limit=50,
                )
                frontier = []
                for e in edges:
                    b = str(e["to_qualified_name"])
                    if b and b not in bases:
                        bases.append(b)
                        frontier.append(str(e["to_symbol_id"]))
        except Exception as err:  # noqa: BLE001 — hierarchy is best-effort
            degradations.partial("code_index", "inherited_dispatch_dropped", err)
            bases = []
        for b in bases:
            for r in await repo.symbols_by_name(org, ns, f"{b}::{method}", limit=3):
                sid = str(r["symbol_id"])
                if sid not in seen and str(r["qualified_name"]) != q:
                    seen.add(sid)
                    out.append({**r, "via": "inherits"})
    return out[:6]
