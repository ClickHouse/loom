"""Java: classes, interfaces, enums, records, methods, imports, and the SQL the file
runs.

The fast-tier parse of a `.java` file — type declarations as `class` / `interface` / `enum`
/ `record`, methods and constructors as `function` symbols qualified `<pkg
path>::<Class>.<method>`, imports as include specifiers resolved by `jvm_imports` — plus
the SQL islands: the argument of a JDBC (`prepareStatement`, `executeQuery`,
`executeUpdate`, `execute`, `addBatch`), Spring `JdbcTemplate` (`query`, `queryForObject`,
`queryForList`, `update`, `batchUpdate`), JPA (`createQuery`, `createNativeQuery`) or jOOQ
(`fetch`, `execute`, `resultQuery`) client method (`JAVA_CLIENT_METHODS`), the value of a
`@Query` / `@NativeQuery` / MyBatis `@Select` `@Insert` `@Update` `@Delete` annotation
(`JAVA_SQL_ANNOTATIONS`), `String.format` with `%s` holes, `+` concatenation, text blocks,
and bare SQL-shaped literals. Outside the extractor stamp with the other lane parsers.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from server.code.domain.extract import bounded_parse, jvm_imports
from server.code.domain.extract.lang_code_islands import CodeSqlUnits, IslandGrammar, code_sql_units
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.treesitter import ParsedFile, Symbol, node_text

LANG_JAVA = "java"

JAVA_CLIENT_METHODS: dict[str, str] = {
    # JDBC
    "prepareStatement": "",
    "prepareCall": "",
    "executeQuery": "",
    "executeUpdate": "",
    "execute": "",
    "executeLargeUpdate": "",
    "addBatch": "",
    "nativeSQL": "",
    # Spring JdbcTemplate / NamedParameterJdbcTemplate
    "query": "",
    "queryForObject": "",
    "queryForList": "",
    "queryForMap": "",
    "queryForRowSet": "",
    "queryForStream": "",
    "update": "",
    "batchUpdate": "",
    # JPA / Hibernate
    "createQuery": "",
    "createNativeQuery": "",
    "createNamedQuery": "",
    "createSQLQuery": "",
    # jOOQ / R2DBC / clickhouse-java
    "fetch": "",
    "fetchOne": "",
    "fetchAny": "",
    "resultQuery": "",
    "sql": "",
    "executeAndWait": "clickhouse",
    "queryAll": "clickhouse",
    "queryRecords": "clickhouse",
}
JAVA_SQL_ANNOTATIONS: dict[str, str] = {
    "Query": "",
    "NativeQuery": "",
    "Select": "",
    "Insert": "",
    "Update": "",
    "Delete": "",
    "SqlQuery": "",
    "SqlUpdate": "",
    "Sql": "",
}
_STRING_NODES = frozenset({"string_literal", "text_block"})
_ESCAPES = {"\\n": "\n", "\\t": "\t", "\\\\": "\\", '\\"': '"', "\\'": "'"}
_ESCAPE_RE = re.compile(r"\\[ntr\\\"']")
_TYPE_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "interface",
}


@lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_java

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_java.language()))


def java_callee(call: Any, source: bytes) -> tuple[str, str]:
    """(method, object) of a `method_invocation`: `jdbc.query(...)` →
    ("query", "jdbc"); `String.format(...)` → ("format", "String")."""
    name = call.child_by_field_name("name")
    obj = call.child_by_field_name("object")
    obj_name = node_text(obj, source).rsplit(".", 1)[-1] if obj is not None else ""
    return (node_text(name, source) if name is not None else ""), obj_name


def java_string_value(node: Any, source: bytes) -> tuple[str, bool]:
    """A string literal with the common escapes decoded; a text block with
    its delimiters and the first line break stripped."""
    raw = node_text(node, source)
    block = raw.startswith('"""') and raw.endswith('"""') and len(raw) >= 6
    if node.type == "text_block" or block:
        body = raw[3:-3] if block else raw
        if body.startswith("\n"):
            body = body[1:]
        return body, False
    body = raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] == '"' else raw
    return _ESCAPE_RE.sub(lambda m: _ESCAPES.get(m.group(0), m.group(0)), body), False


JAVA_ISLANDS = IslandGrammar(
    lang=LANG_JAVA,
    call_node="method_invocation",
    string_nodes=_STRING_NODES,
    methods=JAVA_CLIENT_METHODS,
    callee=java_callee,
    string_value=java_string_value,
    format_methods=frozenset({"format", "formatted"}),
    annotations=JAVA_SQL_ANNOTATIONS,
    annotation_node="annotation",
    assign_nodes=(
        ("variable_declarator", "name", "value"),
        ("assignment_expression", "left", "right"),
    ),
    aug_assign_node=("assignment_expression", "left", "operator", "right"),
    chain_methods=frozenset({"append"}),
    chain_seed_node="object_creation_expression",
)


def _params(node: Any, source: bytes) -> str:
    p = node.child_by_field_name("parameters")
    return node_text(p, source) if p is not None else "()"


def parse_java(path: str, source: bytes) -> ParsedFile:
    """Type declarations, methods and constructors of one Java file. Its imports stay off
    `pf.includes`: their files are known only at resolution (`java_import_specs`)."""
    tree = bounded_parse.parse(_parser(), source)
    pf = ParsedFile(path=path, lang=LANG_JAVA, tree=tree, source=source)
    mod = module_scope(path)

    def add(name: str, kind: str, sig: str, node: Any, scope: list[str]) -> None:
        inner = ".".join([*scope, name])
        pf.symbols.append(
            Symbol(
                qualified_name=f"{mod}::{inner}",
                name=name,
                kind=kind,
                signature=sig,
                path=path,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
            )
        )

    def visit(n: Any, scope: list[str]) -> None:
        t = n.type
        if t in _TYPE_KINDS:
            name = n.child_by_field_name("name")
            if name is not None:
                nm = node_text(name, source)
                add(nm, _TYPE_KINDS[t], f"{_TYPE_KINDS[t]} {nm}", n, scope)
                for c in n.children:
                    visit(c, [*scope, nm])
                return
        elif t in ("method_declaration", "constructor_declaration"):
            name = n.child_by_field_name("name")
            if name is not None:
                # `function`, the edge walker's caller kind, qualified under the class
                add(node_text(name, source), "function", _params(n, source), n, scope)
        for c in n.children:
            visit(c, scope)

    visit(tree.root_node, [])
    return pf


def _import_nodes(pf: ParsedFile) -> list[Any]:
    """The file's `import_declaration` nodes. On a tree without errors, the root's children:
    Java allows an import only at the top of a compilation unit, before its types. On one
    with an error, every node, in source order: recovery can move an import below the
    root."""
    if pf.tree is None:
        return []
    root = pf.tree.root_node
    if not root.has_error:
        return [n for n in root.children if n.type == "import_declaration"]
    out: list[Any] = []
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "import_declaration":
            out.append(n)
        stack.extend(reversed(n.children))
    return out


def java_imports(pf: ParsedFile) -> list[str]:
    """The file's import texts, `static` dropped (`a.b.C`, `a.b.*`)."""
    out: list[str] = []
    for n in _import_nodes(pf):
        spec = node_text(n, pf.source).removeprefix("import").strip().rstrip(";").strip()
        out.append(spec.removeprefix("static").strip())
    return out


def _import_decls(pf: ParsedFile) -> list[tuple[str, bool, bool]]:
    """(dotted path, static, on demand) of each import: the `scoped_identifier` text with
    whitespace removed, whether a `static` token is present, whether an `asterisk` is. An
    import recovery left without its name is none."""
    out: list[tuple[str, bool, bool]] = []
    for n in _import_nodes(pf):
        name = next(
            (c for c in n.named_children if c.type in ("scoped_identifier", "identifier")), None
        )
        if name is None:
            continue
        kinds = {c.type for c in n.children}
        dotted = "".join(node_text(name, pf.source).split())
        out.append((dotted, "static" in kinds, "asterisk" in kinds))
    return out


def java_import_specs(pf: ParsedFile) -> list[str]:
    """The include specifiers (`jvm_imports.import_specs`) of the class each import names:
    the path of a single-type import or a static on-demand one, the path less its member
    of a static member import, and the path of a type on-demand import whose last segment
    starts upper-case (`import a.b.Outer.*;`). A package on-demand import and a platform
    import name none."""
    package = java_package(pf)
    out: dict[str, None] = {}
    for dotted, static, on_demand in _import_decls(pf):
        if static and not on_demand:
            dotted = dotted.rpartition(".")[0]
        elif on_demand and not static and not dotted.rpartition(".")[2][:1].isupper():
            continue
        if dotted and not jvm_imports.is_platform(dotted):
            out.update(dict.fromkeys(jvm_imports.import_specs(pf.path, package, dotted)))
    return list(out)


def java_file_dialect(pf: ParsedFile) -> str:
    """What the imports say the file talks to: clickhouse-java → clickhouse,
    org.postgresql → postgres, com.mysql → mysql, org.sqlite → sqlite."""
    for spec in java_imports(pf):
        low = spec.lower()
        if "clickhouse" in low:
            return "clickhouse"
        if "postgresql" in low:
            return "postgres"
        if "mysql" in low or "mariadb" in low:
            return "mysql"
        if "sqlite" in low:
            return "sqlite"
    return ""


def java_package(pf: ParsedFile) -> str:
    """The file's `package a.b.c;`, '' when absent."""
    if pf.tree is None:
        return ""
    for n in pf.tree.root_node.children:
        if n.type == "package_declaration":
            for c in n.named_children:
                if c.type in ("scoped_identifier", "identifier"):
                    return node_text(c, pf.source)
    return ""


def java_sql_units(pf: ParsedFile) -> CodeSqlUnits:
    return code_sql_units(pf, JAVA_ISLANDS, java_file_dialect(pf))


__all__ = [
    "JAVA_CLIENT_METHODS",
    "JAVA_ISLANDS",
    "JAVA_SQL_ANNOTATIONS",
    "LANG_JAVA",
    "java_callee",
    "java_file_dialect",
    "java_import_specs",
    "java_imports",
    "java_package",
    "java_sql_units",
    "java_string_value",
    "parse_java",
]
