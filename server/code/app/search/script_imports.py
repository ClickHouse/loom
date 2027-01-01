"""Keep the names a script example imports together with the named entry."""

from __future__ import annotations

import asyncio
import re
from typing import NamedTuple

from server.code.app.search import called_helpers, script_bindings
from server.code.app.search import connectivity as graph
from server.code.app.search.related_methods import _eligible, _place, place_support
from server.code.app.search.script_evidence import _MAX_BODY, _code, _production_path, parse_script
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.lang_typescript import _INDEX_FILES
from server.code.domain.extract.lang_typescript_imports import import_candidates, stem_forms
from server.code.domain.extract.lang_typescript_nodes import _grammar_for
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.extract.ts_call_sites import ScriptCalls
from server.code.domain.extract.ts_reexports import reexport_steps
from server.code.domain.index.state import IndexState
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo

_IMPORT = re.compile(
    r"""\bimport\s*\{\s*(\w+(?:\s*,\s*\w+){1,2})\s*,?\s*}\s*from\s*(['"])([\w-]+)\2"""
)
_LIST = re.compile(r"(`\w+`(?:,\s*`\w+`)?(?:,? and |, )`\w+`) imported\b")
_BLOCK = re.compile(r"```(?:js|ts|javascript|typescript) .*?```")
_EXPORT = re.compile(r"""\s*export\s*\{[\w,\s]+}\s*from\s*(['"])(\.\.?/[\w./-]+)\1\s*;?\s*""")


class _Plan(NamedTuple):
    root: CodeUnit
    clause: CodeUnit
    spec: str
    definitions: list[CodeUnit]
    alias: bool


def _names(query: str, entry: CodeUnit) -> list[str]:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source

    name = bare_name(entry.symbol)
    prose = _BLOCK.sub(" ", query)
    if not asks_for_behavior_source(prose) or len(re.findall(r"\bimport(?:ed)?\b", query)) != 1:
        return []
    if match := _IMPORT.search(query):
        if match[3] != entry.path.rsplit("/", 1)[-1].rsplit(".", 1)[0]:
            return []
        names = re.findall(r"\w+", match[1])
    elif match := _LIST.search(prose):
        names = re.findall(r"`(\w+)`", match[1])
    else:
        return []
    if len(set(names)) != len(names) or name not in names or not called_names(query) <= set(names):
        return []
    if not re.search(rf"(?<![\w.]){re.escape(name)}\s*\(", query):
        return []
    return [n for n in names if n != name]


def _plan(st: _SearchState, ranked: list[CodeUnit], query: str) -> _Plan | None:
    fixed = len(st.definition_rows)
    if fixed not in (1, 2) or not _eligible(st, ranked, query, fixed=fixed):
        return None
    roots = [u for u in ranked[:fixed] if u.kind == "function"]
    entries = [u for u in ranked[:fixed] if u.symbol.count("::") == 1]
    if len(roots) != 1 or len(entries) != 1:
        return None
    root, entry = roots[0], entries[0]
    primary = bare_name(root.symbol)
    if fixed == 2 and (
        entry.kind != "class_skeleton"
        or bare_name(entry.symbol) != primary
        or not re.fullmatch(
            rf"export\s+const\s+{re.escape(primary)}(?:\s*:\s*\w+)?\s*=\s*\w+\.{re.escape(primary)};?",
            _code(entry),
        )
    ):
        return None
    if not (names := _names(query, entry)):
        return None
    clauses = [
        u
        for u in ranked
        if u.path == entry.path
        and not u.symbol
        and len(u.body) <= _MAX_BODY
        and all(n in u.body for n in names)
        and _EXPORT.fullmatch(u.body)
    ]
    if len(clauses) != 1:
        return None
    clause = clauses[0]
    definitions = []
    for name in names:
        steps = reexport_steps(clause.body, name)
        if len(steps) != 1:
            return None
        spec, target = steps[0]
        if target != name:
            # A value imported under another name needs the alias itself.
            constants = [
                u
                for u in ranked
                if u.kind == "class_skeleton"
                and u.symbol.count("::") == 1
                and bare_name(u.symbol) == target
            ]
            if (
                len(names) != 1
                or len(constants) != 1
                or not re.search(rf"\b{re.escape(target)}\b", root.body)
                or not re.search(
                    rf"(?:=>|return|[,(])\s*{re.escape(name)}\b", _IMPORT.sub("", query)
                )
            ):
                return None
            return _Plan(root, clause, spec, constants, True)
        if not re.search(rf"(?<![\w.]){re.escape(name)}\s*\(", query):
            return None
        row = st.script_definitions.get(name)
        if not row or len(row.get("symbol_ids") or ()) != 1:
            return None
        definitions.append(unit_from_chunk(row))
    return _Plan(root, clause, spec, definitions, False)


class _Modules(NamedTuple):
    probed: set[str]
    live: set[str]

    def resolves(self, choices: set[str], path: str) -> bool:
        return choices <= self.probed and choices & self.live == {path}


def _probes(choices: list[str], definitions: list[CodeUnit]) -> set[str]:
    # An index file can be imported through its directory or by its own stem.
    # Check the competitors for each spelling in the same file read.
    paths = set(choices)
    for definition in definitions:
        paths.update(stem_forms(definition.path))
    for path in tuple(paths):
        directory, _, filename = path.rpartition("/")
        if filename in _INDEX_FILES:
            paths.update(stem_forms(path))
            paths.update(stem_forms(directory or "."))
    return paths


def _compared(file: ParsedFile, root: CodeUnit, module: str, name: str, modules: _Modules) -> bool:
    """A property, parameter or comment with the same spelling is not the imported value."""
    sites = ScriptCalls(file)._occurrences(name.encode())
    if not sites or len(sites) != 2:
        return False
    binding, read = sites
    spec = binding.parent
    if spec.type != "import_specifier" or spec.child_by_field_name("alias"):
        return False
    statement = spec.parent.parent.parent
    source = statement.child_by_field_name("source")
    op = read.parent.child_by_field_name("operator")
    return bool(
        statement.type == "import_statement"
        and source
        and not any(c.type == "type" for n in (spec, statement) for c in n.children)
        and source.text[1:-1].startswith((b"./", b"../"))
        and modules.resolves(set(import_candidates(root.path, source.text[1:-1].decode())), module)
        and root.start_line <= read.start_point[0] + 1 <= root.end_line
        and read.parent.type == "binary_expression"
        and op
        and op.type in {"===", "!=="}
    )


def _verified(
    sources: dict[str, bytes],
    module: str,
    plan: _Plan,
    ranked: list[CodeUnit],
    modules: _Modules,
) -> list[CodeUnit]:
    files = {}
    for path, data in sources.items():
        tree = parse_script(path, data)
        if not tree or tree.root_node.has_error or b"\\u" in data:
            return []
        files[path] = ParsedFile(path=path, lang=_grammar_for(path), tree=tree, source=data)
    # Reject text in comments and strings, and type-only aliases.
    clause = plan.clause
    if not any(
        node.type == "export_statement"
        and node.start_point[0] + 1 == clause.start_line
        and node.end_point[0] + 1 == clause.end_line
        and node.text == clause.body.strip().encode()
        for node in files[clause.path].tree.root_node.named_children
    ):
        return []
    paths = {u.path for u in plan.definitions}
    if paths != {module}:
        # A single intermediate module can collect the exports of several files.
        statements = files[module].tree.root_node
        if statements.named_child_count > 24:
            return []
        targets = []
        for stmt in statements.named_children:
            if stmt.is_extra:
                continue
            if stmt.type != "export_statement" or not (
                match := re.fullmatch(
                    rb"""export\s*\*\s*from\s*(['"])(\.\.?/[\w./-]+)\1;?""", stmt.text
                )
            ):
                return []
            choices = set(import_candidates(module, match[2].decode()))
            for path in paths & choices:
                if not modules.resolves(choices, path):
                    return []
                targets.append(path)
        if any(targets.count(p) != 1 for p in paths):
            return []
    helpers = []
    for unit in plan.definitions:
        exports = [
            n
            for n in files[unit.path].tree.root_node.named_children
            if n.type == "export_statement"
            and n.start_point[0] + 1 == unit.start_line
            and n.end_point[0] + 1 == unit.end_line
        ]
        name = bare_name(unit.symbol)
        kind = "const" if plan.alias else "function"
        if len(exports) != 1 or not re.match(
            rf"export\s+{kind}\s+{re.escape(name)}\b", exports[0].text.decode()
        ):
            return []
        if plan.alias:
            return (
                plan.definitions
                if _compared(files[plan.root.path], plan.root, module, name, modules)
                else []
            )
        # Follow a direct return only to an unshadowed declaration in the same file.
        sites = called_helpers._script_sites(unit, called_helpers._source(unit))
        for _, line, callee in sites:
            matches = [
                u
                for u in ranked
                if u.path == unit.path
                and u.symbol == unit.symbol.rpartition("::")[0] + "::" + callee
            ]
            if len(matches) != 1 or matches[0] in plan.definitions:
                continue
            if script_bindings._bound(
                ScriptCalls(files[unit.path]), unit, matches[0], line, body=True
            ):
                helpers.append(matches[0])
    return plan.definitions + (helpers if len(helpers) == 1 else [])


def _seed_ids(
    st: _SearchState, seeds: list[CodeUnit]
) -> tuple[dict[str, str], dict[str, CodeUnit]]:
    ids = {
        str(r["chunk_id"]): r["symbol_ids"][0]
        for r in [*st.definition_rows, *st.script_definitions.values()]
        if len(r.get("symbol_ids") or ()) == 1
    }
    symbols = {}
    for u in seeds:
        if u.unit_id in ids:
            symbols[ids[u.unit_id]] = u
        elif len(sids := st.ranked_symbols.get(u.unit_id, [])) == 1:
            symbols[sids[0]] = u
    return ids, symbols


async def place_script_imports(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    from server.code.app.search.function_question import group_subject

    if any(u.namespace for u in duplicates) or not (plan := _plan(st, ranked, query)):
        return ranked
    fixed = len(st.definition_rows)
    seeds = ranked[:fixed] + plan.definitions
    units = [*seeds, plan.clause]
    if (
        any(
            not u.unit_id
            or u.elided
            or u.granularity != "unit"
            or not 0 < len(u.body) <= _MAX_BODY
            or not u.path.endswith(called_helpers._SCRIPT)
            or not _production_path(u.path)
            for u in units
        )
        or len({u.unit_id for u in ranked}) != len(ranked)
        or any(
            u.path == d.path and u.symbol == unnumbered(d.symbol) for u in seeds for d in duplicates
        )
        or not group_subject(query, ranked[:_FIRST_PAGE], tuple(u.unit_id for u in units))
    ):
        return ranked
    ids, symbols = _seed_ids(st, seeds)
    if len(symbols) != len(seeds):
        return ranked

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        allowed = graph._eligible(org, ns, "", "")
        if not all(allowed(u.path) for u in units):
            return ranked, frozenset()
        nodes = await graph._definitions(repo, org, ns, list(symbols), allowed)
        if nodes.keys() != symbols.keys() or any(
            not graph._owns(nodes[sid], u, first=True) or nodes[sid]["end_line"] != u.end_line
            for sid, u in symbols.items()
        ):
            return ranked, frozenset()
        files = await graph._verify_files(repo, org, ns, nodes)
        choices = import_candidates(plan.clause.path, plan.spec)
        paths = _probes(choices, plan.definitions)
        if not all(map(allowed, paths)):
            return ranked, frozenset()
        live = await repo.file_rows_for_paths(org, ns, sorted(paths))
        modules = set(choices).intersection(live)
        if len(modules) != 1:
            return ranked, frozenset()
        module = modules.pop()
        if (
            not _production_path(module)
            or live[module]["index_error"]
            or not live[module]["indexed_commit"]
        ):
            return ranked, frozenset()
        files[module] = live[module]
        sources = await script_bindings.verified_sources(
            org, ns, pin["git_head"]["value"], files, list(files)
        )
        if not script_bindings.matching_text(sources, units):
            raise graph._Gap("stale seed")
        selected = await asyncio.to_thread(
            _verified, sources, module, plan, ranked, _Modules(paths, set(live))
        )
        if not selected or not script_bindings.matching_text(sources, selected):
            return ranked, frozenset()
        if plan.alias:
            return ranked, frozenset([plan.clause.unit_id])
        order = place_support(ranked, selected, query, fixed=fixed)
        if order is ranked:
            return ranked, frozenset()
        known = {u.unit_id for u in ranked}
        await graph.annotate_added(
            repo,
            org,
            ns,
            {
                ids[u.unit_id]: u
                for u in order[fixed : fixed + len(selected)]
                if u.unit_id not in known
            },
        )
        return order, frozenset(u.unit_id for u in selected)

    try:
        order, selected = await graph.bounded_walk(
            repo, org, ns, st, build, metric="called_helpers"
        )
    except graph._Gap as exc:
        called_helpers.note_gap(st, exc)
        return ranked
    if not selected:
        return ranked
    if plan.alias:
        # The export list has no symbol to check for caller requests.
        indices = tuple(ranked.index(u) for u in (plan.root, *plan.definitions))
        clause = ranked.index(plan.clause)
        return _place(
            st,
            ranked,
            query,
            duplicates,
            indices,
            fixed=fixed,
            entry=clause,
            priority=(*indices, clause),
        )
    st.body_group = tuple(u.unit_id for u in order[fixed : fixed + len(selected)])
    st.supporting_ids = tuple(u.unit_id for u in ranked[:fixed])
    st.work["called_helpers"] = len(selected)
    st.result.score_explanation_extra = f"called_helpers={len(selected)}"
    return order
