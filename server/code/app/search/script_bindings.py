"""Confirm the script bindings of a short call chain at the pinned revision."""

from __future__ import annotations

import asyncio
import posixpath
import re
from contextlib import aclosing
from itertools import pairwise
from typing import Any

from server.code.app.index import gitrepo
from server.code.app.index.mirrors import present_dir
from server.code.app.read import _verified_blob
from server.code.app.search import connectivity as graph
from server.code.app.search.public_import import callback_methods
from server.code.domain.extract import bounded_parse
from server.code.domain.extract.lang_typescript_nodes import _FUNCTION_LIKE, _grammar_for, _parser
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.extract.ts_call_sites import ScriptCalls
from server.code.domain.index.repos import externally_indexed, repo_for_namespace
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_MAX_BYTES = 128 * 1024  # not a setting: one source allowance across a whole call chain


def _imported(node: Any, caller: str, target: str) -> bool:
    """One unaliased relative import, including a typed file with an emitted suffix."""
    spec = node.parent
    if spec.type != "import_specifier" or spec.child_by_field_name("alias") is not None:
        return False
    stmt = spec.parent.parent.parent
    if stmt.type != "import_statement" or stmt.parent.type != "program":
        return False
    if any(c.type == "type" for n in (spec, stmt) for c in n.children):
        return False
    path = stmt.child_by_field_name("source")
    if not path:
        return False
    rel = path.text[1:-1].decode()
    if not rel.startswith(("./", "../")):
        return False
    dest = posixpath.normpath(posixpath.join(posixpath.dirname(caller), rel))
    return dest == target or dest == re.sub(r"\.([mc]?)ts$", r".\1js", target)


def _receiver_callback(node: Any) -> bool:
    """An inline callback can supply the behavior of a method that registers it."""
    args = node.parent
    if args.type != "arguments" or args.named_children[0] != node:
        return False
    call = args.parent
    if call.type != "call_expression" or call.parent.type != "expression_statement":
        return False
    block = call.parent.parent
    member = call.child_by_field_name("function")
    return bool(
        block.type == "statement_block"
        and block.parent.type == "method_definition"
        and member
        and member.type == "member_expression"
        and (owner := member.child_by_field_name("object"))
        and owner.type == "this"
    )


def _in_caller(call: Any, caller: CodeUnit) -> bool:
    """The graph can attribute a nested function's return to its enclosing method."""
    node = call.parent
    while node is not None:
        if node.type == "arrow_function" and _receiver_callback(node):
            node = node.parent
            continue
        if node.type in _FUNCTION_LIKE or node.type in {
            "class_body",
            "generator_function_declaration",
        }:
            return False
        if node.type in {"function_declaration", "method_definition"}:
            name = node.child_by_field_name("name")
            item = node.parent if node.parent.type == "export_statement" else node
            return (
                name is not None
                and name.text == graph._leaf(caller.symbol).encode()
                and item.start_point[0] + 1 == caller.start_line
                and item.end_point[0] + 1 == caller.end_line
            )
        node = node.parent
    return False


def _bound(
    source: ScriptCalls, caller: CodeUnit, helper: CodeUnit, line: int | None, *, body: bool
) -> bool:
    """Every mention must be the declaration, the named import or a direct call."""
    name = graph._leaf(helper.symbol)
    nodes = source._occurrences(name.encode())
    if not nodes:
        return False
    declarations = calls = 0
    for node in nodes:
        parent = node.parent
        if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
            if node.start_point[0] + 1 == line:
                if not _in_caller(parent, caller):
                    return False
                calls += 1
            continue
        if body:
            if parent.type != "function_declaration" or parent.child_by_field_name("name") != node:
                return False
            item = parent.parent if parent.parent.type == "export_statement" else parent
            if (
                item.parent.type != "program"
                or item.start_point[0] + 1 != helper.start_line
                or item.end_point[0] + 1 != helper.end_line
                or (caller.path != helper.path and item.type != "export_statement")
            ):
                return False
        elif not _imported(node, caller.path, helper.path):
            return False
        declarations += 1
    return declarations == 1 and (line is None or calls == 1)


def _method(source: ScriptCalls, root: CodeUnit) -> bool:
    """Require a class method with no other use that could replace it or its owner."""
    parts = root.symbol.split("::")
    if len(parts) != 3:
        return False
    _, owner, name = parts
    methods = source._occurrences(name.encode())
    owners = source._occurrences(owner.encode())
    if not owners or not methods or len(methods) != 1:
        return False
    method = methods[0].parent
    if (
        method.type != "method_definition"
        or method.child_by_field_name("name") != methods[0]
        or method.start_point[0] + 1 != root.start_line
        or method.end_point[0] + 1 != root.end_line
        or method.parent.type != "class_body"
    ):
        return False
    cls = method.parent.parent
    declaration = cls.child_by_field_name("name")
    if cls.type != "class_declaration" or declaration not in owners:
        return False
    item = cls.parent if cls.parent.type == "export_statement" else cls
    if item.parent.type != "program":
        return False
    for node in owners:
        if node == declaration:
            continue
        if node.type == "type_identifier" and node.parent.type != "class_declaration":
            continue
        if (
            node.parent.type != "new_expression"
            or node.parent.child_by_field_name("constructor") != node
        ):
            return False
    return True


def matching_text(sources: dict[str, bytes], chain: list[CodeUnit]) -> dict[str, str]:
    """A matching path and name are insufficient if a chunk moved since the search."""
    try:
        text = {path: data.decode() for path, data in sources.items()}
    except UnicodeDecodeError:
        return {}
    for u in chain:
        excerpt = retained_source_lines(
            dict(content=u.body, start_line=u.start_line, end_line=u.end_line)
        )
        if u.path not in text:
            return {}
        actual = text[u.path].split("\n")[u.start_line - 1 : u.end_line]
        if not excerpt or "".join(excerpt).removesuffix("\n") != "\n".join(actual):
            return {}
    return text


def _matches(
    sources: dict[str, bytes], chain: list[CodeUnit], lines: list[int], direct: bool
) -> bool:
    if not (text := matching_text(sources, chain)):
        return False
    root = chain[0]
    if root.path.endswith(".py"):
        return callback_methods(text[root.path], chain, direct=direct)
    modules = {}
    for path, data in sources.items():
        if b"\\u" in data or re.search(rb"\b(?:eval|with)\s*\(", data):
            return False
        lang = _grammar_for(path)
        tree = bounded_parse.parse(_parser(lang), data)
        if tree.root_node.has_error:
            return False
        modules[path] = ScriptCalls(ParsedFile(path=path, lang=lang, tree=tree, source=data))
    if root.symbol.count("::") == 1:
        if not _bound(modules[root.path], root, root, None, body=True):
            return False
    elif not _method(modules[root.path], root):
        return False
    for (caller, helper), line in zip(pairwise(chain), lines, strict=True):
        local = caller.path == helper.path
        if not _bound(modules[helper.path], caller, helper, line if local else None, body=True):
            return False
        if not local and not _bound(modules[caller.path], caller, helper, line, body=False):
            return False
    return True


async def verified_sources(
    org: str,
    ns: str,
    head: str,
    files: dict[str, dict[str, Any]],
    paths: list[str],
) -> dict[str, bytes]:
    """Use the same paths and hashes as the graph, with no additional index query."""
    cfg = repo_for_namespace(org, ns)
    if not cfg or externally_indexed(cfg) or not (directory := await present_dir(cfg)):
        raise graph._Gap("incomplete graph")
    sources = {}
    remaining = _MAX_BYTES
    async with aclosing(gitrepo.LocalBlobBatch(directory)) as batch:
        for path in dict.fromkeys(paths):
            if path not in files:
                raise graph._Gap("stale definition")
            expected = files[path].get("blob_sha")
            # An oversized file still returns a bounded prefix to the reader.
            if not expected or remaining < gitrepo.OVERSIZE_HEAD_BYTES:
                raise graph._Gap("stale definition")
            data, _ = await _verified_blob(
                directory, path, head, expected, max_bytes=remaining, batch=batch
            )
            if not data or len(data) > remaining:
                raise graph._Gap("stale definition")
            sources[path] = data
            remaining -= len(data)
    return sources


async def verified(
    org: str,
    ns: str,
    head: str,
    files: dict[str, dict[str, Any]],
    chain: list[CodeUnit],
    lines: list[int],
    *,
    direct: bool,
) -> bool:
    sources = await verified_sources(org, ns, head, files, [u.path for u in chain])
    return await asyncio.to_thread(_matches, sources, chain, lines, direct)
