"""Every call one parsed file writes, bound or not, and a lane's call edges: what a pull
request's post-image needs beside the edges `edges_treesitter` binds.

The extractor drops a call it cannot bind and its language's noise names. The overlay looks
for the index's rows in the new text (`overlay_merge`), so it lists every call, each with
the caller the extractor would give it. This module reads private helpers of the stamped
extractor and writes no row, so it is outside the stamp.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Collection, Iterable, Iterator
from dataclasses import replace
from functools import lru_cache
from typing import Any

from server.code.domain.extract.edges_treesitter import (
    _CALL_NODE_BY_LANG,
    CallMiss,
    Edge,
    _call_name,
    _caller_spans,
    _class_locator,
    _is_call,
    remainder_ctor_sites,
)
from server.code.domain.extract.lane_units import (
    LANE_UNIT_LANGS,
    _enclosing_by_line,
    bind_lane_sites,
    lane_module,
)
from server.code.domain.extract.lang_shell_islands import drop_program_misses
from server.code.domain.extract.lang_typescript_imports import drop_external_misses
from server.code.domain.extract.name_scope import drop_test_local_shell_defs, gate_name_table
from server.code.domain.extract.spans import last_span_at
from server.code.domain.extract.treesitter import ParsedFile, Symbol, node_text
from server.code.domain.index.overlay_merge import (
    CONSTRUCTION,
    ELEMENT,
    CallSite,
    NameTable,
    SentText,
    norm,
)

_SCRIPTS = ("typescript", "javascript")
# What a node of the syntax tree is, by its type, in every grammar whose calls are listed
_IMPORT = re.compile(
    r"(?:future_)?import(?:_from)?(?:_statement|_declaration)?|(?:namespace_)?use_declaration"
    r"|using_(?:directive|declaration)|extern_crate_declaration|preproc_include"
)
_PROSE = re.compile(r"comment|^regex|^(?:jsx_)?text$|^jsx_closing_element$|^preproc_arg$")
_STRING = re.compile(r"string|heredoc|escape|char|rune_|str_text")
# `a as b` or `a => b`, and a script's `{ x: y }`. A match starts only at a name's start:
# one tried from each character of a long name reads the rest of it each time.
_ALIAS = re.compile(r"(?<![\w$])([\w$]+)\s+(?:as|=>)\s+([\w$]+)")
_PAIR = re.compile(r"""(?<![\w$])([\w$]+)["']?\s*:\s*([\w$]+)""")
# What a script can write around the module it imports: `(await import("./x")).y as Z`
_AROUND_MODULE = frozenset(
    {"member_expression", "parenthesized_expression", "await_expression", "as_expression"}
)
# The parts of a text: each byte of it is of one
_IN_CODE, _IN_STRING, _IN_PROSE, _IN_IMPORT = range(4)
_PARTS = re.compile(rb"\x00+|\x01+|\x02+|\x03+")
# The languages whose compiler-tier indexer writes a `calls` row where a function imports one
_IMPORT_ROWS = ("python", *_SCRIPTS)


def lists_calls(lang: str) -> bool:
    """Whether every call of a `lang` file can be listed: a language whose grammar marks its
    calls, or a lane with a rule for them."""
    return lang in _CALL_NODE_BY_LANG or bool(_call_kinds(lang))


def _call_kinds(lang: str) -> frozenset[str]:
    """The site kinds of a lane that are calls; none for a language that is no lane."""
    if lang not in LANE_UNIT_LANGS:
        return frozenset()
    rules = lane_module(lang).SITE_RULES
    return frozenset(kind for kind, rule in rules.items() if rule.edge_kind == "calls")


def lane_reference_sites(pf: ParsedFile) -> list[Any]:
    """Every reference site of a lane's file; none for a language that is no lane."""
    return lane_module(pf.lang).reference_sites(pf) if pf.lang in LANE_UNIT_LANGS else []


def sites_of(pf: ParsedFile, lane_sites: Iterable[Any]) -> tuple[CallSite, ...] | None:
    """Every call in the file by line, noise names included, or None when they cannot be
    listed. The caller is the innermost function around it, else the class, else the file by
    its path. `lane_sites` are the file's `lane_reference_sites`."""
    if not lists_calls(pf.lang):
        return None
    if pf.lang in LANE_UNIT_LANGS:
        return _lane_sites(pf, lane_sites)
    if pf.tree is None:
        return None
    call_node = _CALL_NODE_BY_LANG[pf.lang]
    functions = [s for s in pf.symbols if s.kind in ("function", "test") and s.has_body]
    function_at = last_span_at(_caller_spans(pf, functions))
    class_at = _class_locator(pf)
    sites = _element_sites(pf) if pf.lang in _SCRIPTS else []

    def add(name: str, line: int) -> None:
        if name:
            sites.append(_site(pf, function_at(line) or class_at(line), name, line))

    stack = [pf.tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if _is_call(node, call_node, pf.lang):
            name = _call_name(node, pf.source) or _base_constructor(node)
            add(name.split("::")[-1].split(".")[-1], node.start_point[0] + 1)
    for ctor in remainder_ctor_sites(pf):
        if ctor.decline != "copy":  # which constructs nothing a row records
            add(ctor.written.split("::")[-1] or CONSTRUCTION, ctor.line)
    return tuple(sorted(sites, key=lambda s: s.line))


def _base_constructor(call: Any) -> str:
    """The base's constructor, by its name in the index, for a TypeScript `super()`."""
    callee = call.child_by_field_name("function")
    return "constructor" if callee is not None and callee.type == "super" else ""


def _element_sites(pf: ParsedFile) -> list[CallSite]:
    """The components a script's markup renders and the handlers it names, which the ingest
    binds as calls (`ingest_edges._ts_reference_edges`)."""
    from server.code.domain.extract.lang_angular import inline_template_sites
    from server.code.domain.extract.lang_sfc import is_sfc_path, markup_sites
    from server.code.domain.extract.lang_typescript_refs import reference_sites
    from server.code.domain.extract.lang_vue import is_vue_path, template_sites

    found = [s for s in reference_sites(pf) if s[2].startswith("jsx")]
    if is_vue_path(pf.path):
        found += template_sites(pf)
    elif is_sfc_path(pf.path):
        found += markup_sites(pf)
    around = _enclosing_by_line(pf, {line for line, _, _ in found})
    sites = [_site(pf, around.get(line), name, line) for line, name, _ in found]
    if b"@Component" in pf.source:
        sites += [
            CallSite(owner, ELEMENT if kind == "selector" else name, line)
            for line, name, kind, owner in inline_template_sites(pf)
        ]
    return sites


def _lane_sites(pf: ParsedFile, lane_sites: Iterable[Any]) -> tuple[CallSite, ...]:
    kinds = _call_kinds(pf.lang)
    found = [s for s in lane_sites if s[2] in kinds]
    around = _enclosing_by_line(pf, {s[0] for s in found if len(s) == 3})
    sites = []
    for site in found:
        if len(site) == 3:
            caller = around.get(site[0])
        else:  # its tree names the symbol it is read in
            caller = pf.symbols[site[3]] if site[3] >= 0 else None
        sites.append(_site(pf, caller, site[1], site[0]))
    return tuple(sorted(sites, key=lambda s: s.line))


def _site(pf: ParsedFile, caller: Symbol | None, name: str, line: int) -> CallSite:
    # interned: a cached file holds thousands of sites of a few names
    owner = caller.qualified_name if caller else pf.path
    return CallSite(caller=owner, name=sys.intern(name), line=line)


def _go_method_value(node: Any, source: bytes, types: set[str]) -> tuple[str, int] | None:
    """A selector sharing the name of a type can still name a method value."""
    # Calls already count d.M() on the first line. A line break after the
    # dot does not turn M into a second occurrence.
    parent = node.parent
    if (
        parent is not None
        and parent.type == "call_expression"
        and parent.child_by_field_name("function") == node
    ):
        return None
    member = node.child_by_field_name("field")
    if member is None or (name := node_text(member, source)) not in types:
        return None
    return sys.intern(name), member.start_point[0] + 1


def sent_text(pf: ParsedFile) -> SentText:
    """The file's code apart from its strings, by the syntax tree; empty for a lane without
    one, whose every edge is one of its sites. So is a component's markup."""
    if pf.tree is None:
        return SentText()
    source = _script_of(pf)
    parts = bytearray(len(source))
    aliases: dict[str, tuple[str, ...]] = {}
    by_value: dict[int, int] = {}  # node id -> its part, of the imports by an expression
    go_types = (
        {s.name for s in pf.symbols if s.kind in ("type", "struct", "interface")}
        if pf.lang == "go"
        else set()
    )
    selectors: set[tuple[str, int]] = set()

    def mark(node: Any, part: int) -> None:
        size = node.end_byte - node.start_byte
        parts[node.start_byte : node.end_byte] = bytes([part]) * size

    stack = [(pf.tree.root_node, False)]
    while stack:
        node, in_string = stack.pop()
        renamed: list[tuple[str, str]] = []
        if node.type == "variable_declarator":
            found, renamed = _imported_by_value(node, source)
            by_value.update(found)
        elif go_types and node.type == "selector_expression":
            if value := _go_method_value(node, source, go_types):
                selectors.add(value)
        part = _IN_IMPORT if _exports_from(node) else _part_of(node.type)
        part = by_value.get(node.id, part)
        if part or in_string:  # what a string interpolates is code
            mark(node, part)
        if part == _IN_IMPORT:
            renamed = _ALIAS.findall(node_text(node, source))
            # `from a.load import parse` and `import a.load` import no `load`. A script's
            # `import_statement` writes names too, but is in no function, so it has no row
            whole = node.type == "import_statement"
            module = node if whole else node.child_by_field_name("module_name")
            if module is not None:
                mark(module, _IN_PROSE)
        elif part != _IN_PROSE:
            stack.extend((child, part == _IN_STRING) for child in node.named_children)
        for name, alias in renamed:
            aliases[name] = (*aliases.get(name, ()), alias)
    code, quoted, imported = [], [], []
    for run in _PARTS.finditer(parts):
        text, part = source[run.start() : run.end()], parts[run.start()]
        blank = b" " + b"\n" * text.count(b"\n")
        code.append(text if part == _IN_CODE else blank)
        quoted.append(text if part == _IN_STRING else blank)
        imported.append(text if part == _IN_IMPORT and pf.lang in _IMPORT_ROWS else blank)
    defaults: dict[str, str] = {}
    if pf.lang in _SCRIPTS:
        from server.code.domain.extract.lang_sfc import default_import_bindings

        defaults = default_import_bindings(pf)
    packages: dict[str, str] = {}
    if pf.lang == "go":
        from server.code.domain.extract.lang_go import go_import_aliases

        packages = {n: path.rpartition("/")[2] for n, path in go_import_aliases(pf).items()}
    return SentText(
        code=b"".join(code).decode("utf-8", "replace"),
        quoted=b"".join(quoted).decode("utf-8", "replace"),
        imported=b"".join(imported).decode("utf-8", "replace"),
        aliases=aliases,
        defaults=defaults,
        packages=packages,
        go_selectors=frozenset(selectors),
    )


def _script_of(pf: ParsedFile) -> bytes:
    """The bytes the tree was parsed from: a single-file component's script alone."""
    from server.code.domain.extract.lang_sfc import astro_blocks, is_astro_path, is_svelte_path
    from server.code.domain.extract.lang_vue import is_vue_path, sfc_blocks, synthetic_script

    if is_astro_path(pf.path):
        return synthetic_script(pf.source, astro_blocks(pf.source.decode("utf-8", "replace")))
    if is_vue_path(pf.path) or is_svelte_path(pf.path):
        return synthetic_script(pf.source, sfc_blocks(pf.source.decode("utf-8", "replace")))
    return pf.source


@lru_cache(maxsize=4096)
def _part_of(node_type: str) -> int:
    if _IMPORT.fullmatch(node_type):
        return _IN_IMPORT
    if _PROSE.search(node_type):
        return _IN_PROSE
    return _IN_STRING if _STRING.search(node_type) else _IN_CODE


def _exports_from(node: Any) -> bool:
    """Whether a script's node is `export { x } from "./x"`."""
    return node.type == "export_statement" and node.child_by_field_name("source") is not None


def _imported_by_value(
    declarator: Any, source: bytes
) -> tuple[dict[int, int], list[tuple[str, str]]]:
    """What a script's declarator imports by its value, as `const { x: y } = require("./x")`
    and `const y = (await import("./x")).x as Y` do; nothing for any other value. The parts of
    the nodes, by id, that write a name or the module, since the rest is code
    (`import(ENTRY)`), and what it renames: (the name in its module, the name in this file)."""
    value, members = declarator.child_by_field_name("value"), []
    while value is not None and value.type in _AROUND_MODULE:
        if (member := value.child_by_field_name("property")) is not None:
            members.append(member)
        value = value.named_child(0)
    called = value.child_by_field_name("function") if value is not None else None
    if called is None or node_text(called, source) not in ("require", "import"):
        return {}, []
    name, given = declarator.child_by_field_name("name"), value.child_by_field_name("arguments")
    if name.type == "object_pattern":
        renamed = _PAIR.findall(node_text(name, source))
    else:
        renamed = [(node_text(m, source), node_text(name, source)) for m in members[:1]]
    parts = {n.id: _IN_IMPORT for n in (name, *members)}
    parts.update((a.id, _IN_PROSE) for a in given.named_children if a.type == "string")
    if name.type == "identifier" and not members:
        parts[name.id] = _IN_PROSE  # the variable is the whole module
    return parts, renamed


def lane_names(pf: ParsedFile, lane_sites: Iterable[Any]) -> set[str]:
    """The names a lane's sites can bind to anywhere in the repository; none for a language
    that is no lane, whose names `collect_call_names` lists."""
    rules = lane_module(pf.lang).SITE_RULES if pf.lang in LANE_UNIT_LANGS else {}
    return {s[1] for s in lane_sites if s[2] in rules and rules[s[2]].allow_repo_wide}


def lane_call_edges(pf: ParsedFile, table: NameTable) -> list[Edge]:
    """A lane's edges, bound as the ingest binds them; none for a language that is no lane."""
    if pf.lang not in LANE_UNIT_LANGS:
        return []
    lane = lane_module(pf.lang)
    return bind_lane_sites(pf, lane, lane.reference_sites(pf), table, set(pf.includes))


def gated_names(
    pf: ParsedFile, table: NameTable, lost: Collection[str], added: Collection[str]
) -> NameTable:
    """The definitions the ingest lets a call in this file bind to, in a change that removes
    the definitions `lost` and adds `added` (ids)."""
    table = gate_name_table(table, pf.lang)
    if pf.lang == "shell":
        table = drop_test_local_shell_defs(table, pf.path)
    return {
        name: _without_lost(pf, defs, lost, added) if any(d[0] in lost for d in defs) else defs
        for name, defs in table.items()
    }


def _without_lost(
    pf: ParsedFile, defs: list[tuple[str, str, str]], lost: Collection[str], added: Collection[str]
) -> list[tuple[str, str, str]]:
    """The namesakes `defs`, some of them `lost`, that a call in this file can name. Those of
    the module the file imports the name from, so a caller whose import still names the
    removed one is told from one that follows a move. Without such an import, all but the
    lost when the change adds one, since that is where the definition went."""
    roots = {name.split("::")[1] for i, name, _ in defs if i in lost and "::" in name}
    members, modules = set(), set()
    for member, of_member, of_module in _imported_modules(pf):
        if member in roots:
            members |= of_member
        modules |= of_module
    named = [d for d in defs if d[1].partition("::")[0] in (members or modules)]
    if named or not any(d[0] in added for d in defs):
        return named or defs
    return [d for d in defs if d[0] not in lost]


def _imported_modules(pf: ParsedFile) -> Iterator[tuple[str, set[str], set[str]]]:
    """For each name a Python or a script file imports: the name, the modules it can be
    imported from and those it can itself be."""
    from server.code.domain.extract import lang_python, lang_typescript_imports

    def scopes(paths: list[str]) -> set[str]:
        return {lang_python.module_scope(p) for p in paths}

    if pf.lang == "python":
        for spec, member in lang_python.py_import_bindings(pf).values():
            own = lang_python.join_spec(spec, member) if member else spec
            yield (
                member,
                scopes(lang_python.import_candidates(pf.path, spec)),
                scopes(lang_python.import_candidates(pf.path, own)),
            )
    elif pf.lang in _SCRIPTS:
        for name, spec in lang_typescript_imports.import_bindings(pf).items():
            yield name, scopes(lang_typescript_imports.import_candidates(pf.path, spec)), set()


def with_import_paths(pf: ParsedFile, table: NameTable) -> ParsedFile:
    """A Python file with the paths its imports name in place of the modules as written, which
    is how the ingest hands it to the extractor: a call of an imported name then binds in that
    module and to no namesake. The modules known here are those of the definitions in `table`.
    `import queue` beside a `queue.py` can be the library's, so a module of one word counts
    only at the repository's root. One that is unknown, or that several roots hold, gets the
    path of a stub: without any, the extractor would take its names for a library's and bind
    none of them."""
    if pf.lang != "python":
        return pf
    from server.code.domain.extract import lang_python

    written = dict.fromkeys(lang_python.py_star_imports(pf))
    for spec, member in lang_python.py_import_bindings(pf).values():
        written[spec] = None
        if member:
            written[lang_python.join_spec(spec, member)] = None
    modules = {d[1].partition("::")[0] for defs in table.values() for d in defs}
    paths = []
    for spec in written:
        files = lang_python.import_candidates(pf.path, spec)
        if "." not in spec:
            files = [*lang_python.module_files(spec), *lang_python.module_files(f"src/{spec}")]
        known = [p for p in files if p.endswith(".py") and lang_python.module_scope(p) in modules]
        paths.append(known[0] if len(known) == 1 else f"{spec.replace('.', '/')}.pyi")
    return replace(pf, includes=paths)


def declined_sites(pf: ParsedFile, misses: list[CallMiss]) -> tuple[CallSite, ...]:
    """The calls the extractor declined, without those the ingest records none for: a shell
    program, a name imported from a library."""
    kept: Iterable[Any] = misses
    if pf.lang == "shell":
        kept = drop_program_misses(misses)
    elif pf.lang in ("typescript", "javascript"):
        kept = drop_external_misses(pf, misses, set(pf.includes))
    return tuple(
        CallSite(
            caller=norm(m.from_qualified_name),
            name=m.callee_name,
            line=m.line,
            text=m.call_text,
            disposition=m.disposition,
            candidates=m.candidates,
        )
        for m in kept
    )
