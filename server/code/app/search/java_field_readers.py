"""Connect a documented fluent Java setting to branches that consume the field it stores."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from typing import Any, NamedTuple

from server.code.app.search import called_helpers, script_bindings
from server.code.app.search import connectivity as graph
from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.java_context import _method, matches_receiver
from server.code.app.search.java_documentation import _javadoc, complete_chains, plain_receiver
from server.code.app.search.java_members import _LITERAL, _request
from server.code.app.search.java_overloads import _literal, _quote
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.related_methods import _eligible, place_support
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.lang_java import _modifiers, parse_java
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.treesitter import Symbol, node_text
from server.code.domain.index.state import IndexState
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo

_BRANCHES = {"if_statement", "switch_expression", "ternary_expression", "while_statement"}
_CALLS = re.compile(r"(?<![\w$.])([a-z]\w*)(?: *\. *[a-z]\w* *\([^()]*\))+")


class _Setting(NamedTuple):
    setter: CodeUnit
    doc: CodeUnit
    field: str
    parameter: str


def _examples(text: str) -> list[str]:
    # A line break before a dot can separate the last call from the rest.
    code = re.sub(r"\)\s+\.", ").", _LITERAL.sub(_quote, text))
    return [calls for _, calls in complete_chains(code)]


def _documents(doc: CodeUnit, chain: str) -> bool:
    source = _javadoc(doc)
    if doc.via != "both" or not source.endswith("*/") or source.count("*/") != 1:
        return False
    # Ignore presentation tags, but keep the sequence, arity and literal kinds.
    for sample in re.findall(r"<pre>(.*?)</pre>", source, re.S):
        code = re.sub(r"(?m)^[ \t]*\*[ \t]*|</?(?:strong|b|code|em)>", "", sample)
        if "//" not in code and "/*" not in code and chain in _examples(" ".join(code.split())):
            return True
    return False


def _same_object(text: str, receiver: str, owner: str) -> bool:
    # A bare invocation can be the real question. A receiver mentioned
    # outside a call can have a different type in a longer declaration.
    rest = _CALLS.sub(" ", text).replace("`", "")
    rest = re.sub(rf"\b{re.escape(owner)} +(?:(?:named|called) +)?{receiver}\b", "", rest)
    return (
        not re.search(rf"[()]|\. *<|\b{receiver}\b", rest)
        and plain_receiver(text, receiver)
        and matches_receiver(text, receiver, owner)
    )


def _setting(ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]) -> _Setting | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    page = ranked[:_FIRST_PAGE]
    # Contractions on either side of a declaration must not turn it into a literal.
    query = re.sub(r"(?<=\w)'(?=\w)", "’", query)
    text = _LITERAL.sub(_quote, query)
    objects = _CALLS.findall(text)
    owner = page[0].path.rsplit("/", 1)[-1].removesuffix(".java")
    if (
        not 2 <= len(objects) <= _MAX_NAMES
        or len(set(objects)) != 1
        or not _same_object(text, objects[0], owner)
        or not asks_for_behavior_source(query)
        or not group_subject(query, page, ())
        or any(u.kind == "function" and u.path.endswith(".java") for u in page)
    ):
        return None
    paths = {u.path for u in page if u.kind == "other" and u.via == "both"}
    requests = {"".join(m[0].split()) for m in _CALLS.finditer(_request(text))}
    found = []
    for chain in _examples(query):
        # Another call in the same question can be setup for the setter.
        # Require a question about a call separate from the setting.
        if not requests or objects[0] + chain in requests:
            continue
        terminal = re.search(r"\.(([a-z]\w*)\([^()]*\))\Z", chain)
        if not terminal:
            continue
        name = terminal[2]
        kind = _literal(terminal[1], name)
        if not kind or len(re.findall(rf"\b{re.escape(name)}\s*\(", query)) != 1:
            continue
        candidates = [
            u
            for u in [*ranked, *duplicates]
            if u.path.endswith(".java") and unnumbered(u.symbol).endswith("." + name)
        ]
        if len(candidates) > _MAX_NAMES or len({u.path for u in candidates}) != 1:
            continue
        for u in candidates:
            if u.path not in paths or not (method := _method(0, u)):
                continue
            declaration = re.fullmatch(
                rf"public (?:final )?{method.owner}(?:<[^<>]+>)? {name} *\( *(?:final )?"
                rf"{kind} ([a-z]\w*) *\) *",
                method.declaration,
            )
            if not declaration:
                continue
            if u not in ranked or not (0 < u.lexical_rank <= _POOL_KEEP):
                return None
            # Only a direct copy or a conversion of the single supplied argument.
            stored = re.search(
                rf"(?:^|;|}}) *((?:this\.)?[a-z]\w*) *= *(?:{declaration[1]}|"
                rf"[A-Z]\w*\.[a-z]\w* *\( *{declaration[1]} *\)) *; *return this *; *}}$",
                method.body,
            )
            if not stored or stored[1] == declaration[1]:
                continue
            for doc in ranked:
                if (
                    doc.path == u.path
                    and doc.end_line + 1 == u.start_line
                    and _documents(doc, chain)
                ):
                    found.append(_Setting(u, doc, stored[1].removeprefix("this."), declaration[1]))
    return found[0] if len(found) == 1 else None


def _is_write(target: Any) -> bool:
    while target.parent.type in {"parenthesized_expression", "field_access"}:
        target = target.parent
    parent = target.parent
    if parent.type == "assignment_expression":
        return bool(parent.child_by_field_name("left") == target)
    if parent.type == "variable_declarator":
        return bool(parent.child_by_field_name("name") == target)
    return bool(parent.type == "update_expression")


def _uses(node: Any, source: bytes, field: str) -> bool:
    """Require a branch to read the field or a local built from it."""
    if "static" in _modifiers(node):
        return False
    names = {field}
    branch_end = 0
    read = False
    for part in named_descendants(node):
        if part.type in _BRANCHES:
            # The walk visits the enclosing branch before any nested branch.
            branch_end = max(branch_end, part.end_byte)
        if part.type in {"class_body", "lambda_expression", "method_reference"}:
            return False
        if part.type != "identifier" or (name := node_text(part, source)) not in names:
            continue
        target = part
        # Follow a member read on the stored value or its local consumer.
        # A matching member name on some other object is unrelated.
        while target.parent.type == "field_access":
            access = target.parent
            if (
                access.child_by_field_name("object") != target
                and node_text(access, source) != "this." + field
            ):
                return False
            target = access
        if _is_write(target):
            return False
        parent = target.parent
        if parent.type == "method_invocation":
            if parent.child_by_field_name("object") != target:
                return False
        elif parent.type not in {
            "argument_list",
            "assignment_expression",
            "parenthesized_expression",
            "binary_expression",
            "unary_expression",
            "return_statement",
            "ternary_expression",
        }:
            return False
        if part.start_byte < branch_end:
            read = True
        elif name == field and parent.type == "argument_list":
            # A method-level local stays in scope for the rest of the walk.
            initializer = parent.parent
            local = initializer.parent
            if (
                local.type == "variable_declarator"
                and local.parent.parent == node.child_by_field_name("body")
            ):
                names.add(node_text(local.child_by_field_name("name"), source))
    return read


def _stored(node: Any, source: bytes, setting: _Setting) -> bool:
    """A bare parameter can supply this.field, but must still hold the input."""
    writes = 0
    for part in named_descendants(node):
        if part.type != "identifier":
            continue
        name = node_text(part, source)
        if name == setting.parameter and part.parent.type != "field_access":
            if _is_write(part):
                return False
        elif name == setting.field:
            target = part.parent if part.parent.type == "field_access" else part
            if target.parent.type != "assignment_expression" or not _is_write(target):
                return False
            writes += 1
    return writes == 1


def _readers(setting: _Setting, source: bytes) -> list[Symbol]:
    """Resolve the private instance field inside the setter's own top-level class."""
    root, field = setting.setter, setting.field
    # A Unicode escape can change token boundaries before Java lexing.
    # A standalone non-structural character literal leaves the tree intact.
    char = rb"'\\u(?!00(?:0[aAdD]|22|27|5[cC]))[0-9a-fA-F]{4}'"
    if b"\\u" in re.sub(char, b"''", source):
        return []
    parsed = parse_java(root.path, source)
    if parsed.tree is None or parsed.tree.root_node.has_error:
        return []
    name = root.symbol.rpartition("::")[2].partition(".")[0]
    members = [
        node.child_by_field_name("body")
        for node in parsed.tree.root_node.named_children
        if node.type == "class_declaration"
        and node_text(node.child_by_field_name("name"), source) == name
    ]
    if len(members) != 1 or not members[0]:
        return []
    private = stored = False
    lines = set()
    for node in members[0].named_children:
        if node.type == "field_declaration":
            mods = _modifiers(node)
            if "private" not in mods or mods.intersection({"static", "final"}):
                continue
            private |= any(
                part.type == "variable_declarator"
                and node_text(part.child_by_field_name("name"), source) == field
                for part in node.named_children
            )
        if node.type != "method_declaration":
            continue
        if node.start_point[0] + 1 == root.start_line and node.end_point[0] + 1 == root.end_line:
            stored = _stored(node, source, setting)
        elif _uses(node, source, field):
            lines.add(node.start_point[0] + 1)
    counts = Counter(s.qualified_name for s in parsed.symbols)
    selected = [s for s in parsed.symbols if s.kind == "function" and s.start_line in lines]
    if (
        not private
        or not stored
        or not 1 <= len(lines) == len(selected) <= 2
        or any(counts[s.qualified_name] != 1 or s.qualified_name == root.symbol for s in selected)
    ):
        return []
    return selected


async def _verified(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, setting: _Setting, head: str
) -> dict[str, CodeUnit]:
    root = setting.setter
    allowed = graph._eligible(org, ns, "", "")
    if not allowed(root.path):
        return {}
    paths = [root.path]
    files = await repo.file_rows_for_paths(org, ns, paths)
    sources = await script_bindings.verified_sources(org, ns, head, files, paths)
    if not script_bindings.matching_text(sources, [root, setting.doc]):
        raise graph._Gap("stale seed")
    targets = await asyncio.to_thread(_readers, setting, sources[root.path])
    if not targets:
        return {}
    ids = [*st.ranked_symbols[root.unit_id], *(s.id for s in targets)]
    nodes = await graph._definitions(repo, org, ns, ids, allowed)
    if (
        nodes.keys() != set(ids)
        or len(nodes) != len(ids)
        or any(row["path"] != root.path for row in nodes.values())
        or any(nodes[s.id]["qualified_name"] != s.qualified_name for s in targets)
    ):
        return {}
    checked = await graph._verify_files(repo, org, ns, nodes)
    if checked[root.path]["blob_sha"] != files[root.path]["blob_sha"]:
        raise graph._Gap("stale definition")
    units = await called_helpers.definition_units(repo, org, ns, st.model, root, ids, nodes)
    if not units or not script_bindings.matching_text(sources, units):
        return {}
    return dict(zip(ids[1:], units, strict=True))


async def place_java_readers(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    """Keep the leading hit and offer the configuration and its effects together."""
    query = " ".join(query.split())
    if (
        len(ranked) <= _FIRST_PAGE
        or len(ranked) + len(duplicates) > 3 * _POOL
        or ranked[0].kind != "other"
        or len(query) > MAX_BODY_CHARS
        or ")." not in query
        or st.definition_rows
        or "called_helpers_ms" in st.work
        or st.result.path_prefix
        or any(u.namespace for u in duplicates)
        or not _eligible(st, ranked, query)
        or not (setting := _setting(ranked, query, duplicates))
        or len(st.ranked_symbols.get(setting.setter.unit_id, [])) != 1
    ):
        return ranked

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        readers = await _verified(repo, org, ns, st, setting, pin["git_head"]["value"])
        names = {u.symbol for u in readers.values()}
        if not readers or any(unnumbered(u.symbol) in names for u in duplicates):
            return ranked, frozenset()
        order = place_support(ranked, [setting.setter, *readers.values()], query, fixed=1)
        if order is ranked:
            return ranked, frozenset()
        known = {u.unit_id for u in ranked}
        await graph.annotate_added(
            repo,
            org,
            ns,
            {
                sid: unit
                for sid, unit in zip(readers, order[2 : 2 + len(readers)], strict=True)
                if unit.unit_id not in known
            },
        )
        return order, frozenset(u.unit_id for u in readers.values())

    try:
        order, readers = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        called_helpers.note_gap(st, exc)
        return ranked
    if readers:
        st.body_group = tuple(u.unit_id for u in order[1 : 2 + len(readers)])
        st.group_question = query
        st.result.score_explanation_extra = f"related_methods={len(st.body_group)}"
    return order
