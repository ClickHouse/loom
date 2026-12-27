"""Locate a numeric bound consumed through a Java field annotation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal
from hashlib import sha256
from itertools import accumulate
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


_NUMBER = r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?"
_BOUND = r"[Ww]here is the (exclusive|inclusive) (upper|lower) (?:bound|limit)"
_MARK = r"(?:annotated with|marked with|with) @([A-Z][a-zA-Z0-9]*)"
_REPORT = re.compile(
    rf"(?:[Aa]|[Tt]he|[Mm]y) field {_MARK}\(({_NUMBER})\) is "
    r"(missing|omitted|excluded|present|included) when (?:the )?(?:configured )?"
    rf"([a-z][a-zA-Z]*) is (?:exactly )?({_NUMBER})[.] {_BOUND} (?:checked|enforced)[?.]?"
)
_DIRECT = re.compile(
    rf"{_BOUND} (?:on|for) ([a-z][a-zA-Z]*) (?:checked|enforced) for (?:a )?fields? {_MARK}"
    rf"(?:\(({_NUMBER})\))?[?.]?"
)


def names_annotation(query: str, paths: tuple[str, ...]) -> bool:
    """An annotation name alone cannot establish where its field bound is checked."""
    if not paths or "@" not in query or len(query) > 256:
        return False
    if not re.search(r"\bfields?\b", query, re.I) or not re.search(
        r"\b(?:bound|limit)(?: (?:on|for) \w+)? (?:checked|enforced)\b", query, re.I
    ):
        return False
    markers = {name + ".java" for name in re.findall(r"@([A-Z]\w*)", query)}
    return any(path.rsplit("/", 1)[-1] in markers for path in paths)


def _key(name: str, prop: str, operator: str, decimal: bool) -> bytes:
    return sha256(f"{name}:{prop}:{operator}:{decimal}".encode()).digest()


def bound_request(query: str, catalog: FileCatalog) -> bytes | None:
    if len(query) > 256 or "@" not in query:
        return None
    decimal = False
    if match := _REPORT.fullmatch(query):
        name, value, result, prop, setting, mode, side = match.groups()
        decimal = "." in value
        if Decimal(value) != Decimal(setting) or (result in ("present", "included")) != (
            mode == "inclusive"
        ):
            return None
    elif match := _DIRECT.fullmatch(query):
        mode, side, prop, name, value = match.groups("")
        decimal = "." in value
    else:
        return None
    rows = catalog._owners.get(name, ())
    if (
        len(rows) != 1
        or rows[0].kind != "interface"
        or not rows[0].path.endswith(".java")
        or rows[0].tier != "treesitter"
    ):
        return None
    operator = "<" if side == "upper" else ">"
    return _key(name, prop, operator + ("=" if mode == "inclusive" else ""), decimal)


class _Unit(NamedTuple):
    package: str
    imports: dict[str, str]
    lines: list[str]
    depth: list[int]
    owner: _Declaration


# Keep line coordinates. Outside comments, strings, character literals, and
# Unicode escapes can change the apparent boundaries of a declaration.
_SKIP = re.compile(r"""//[^\n]*|/\*.*?\*/|/\*|["']""", re.S)


def _unit(text: str, owner: _Declaration) -> _Unit | None:
    if len(text) > 32 * 1024 or "\\u" in text or "\r" in text.replace("\r\n", ""):
        return None
    if any(m[0] in ('"', "'", "/*") for m in _SKIP.finditer(text)):
        return None
    lines = _SKIP.sub(lambda m: " " + "\n" * m[0].count("\n"), text).split("\n")
    if (
        not re.fullmatch(r"[A-Z][a-zA-Z0-9]{0,127}", owner.name)
        or owner.tier != "treesitter"
        or not 1 <= owner.start < owner.end <= len(lines)
        or owner.qualified != owner.path[:-5].replace("/", ".") + "::" + owner.name
        or lines[owner.end - 1].strip() != "}"
        or any(s.strip() for s in lines[owner.end :])
    ):
        return None
    header = [s.strip() for s in lines[: owner.start - 1] if s.strip()]
    if not header or not (package := re.fullmatch(r"package ([\w.]+);", header[0])):
        return None
    if not ("/" + owner.path).endswith(
        "/" + package[1].replace(".", "/") + "/" + owner.name + ".java"
    ):
        return None
    imports = {}
    for line in header[1:]:
        item = re.fullmatch(r"import ([\w.]+)[.](\w+);", line)
        if not item or item[2] in imports:
            return None
        imports[item[2]] = item[1]
    depth = list(accumulate((s.count("{") - s.count("}") for s in lines), initial=0))
    return _Unit(package[1], imports, lines, depth, owner)


def _annotation(unit: _Unit) -> str:
    if any(
        unit.imports.get(k) != "java.lang.annotation"
        for k in ("Target", "ElementType", "Retention", "RetentionPolicy")
    ):
        return ""
    header = " ".join(" ".join(unit.lines[unit.owner.start - 1 :]).split())
    m = re.fullmatch(
        r"(?:@Documented )?@Retention\(RetentionPolicy\.RUNTIME\) @Target\(([\w., {}]+)\) "
        rf"public @interface {re.escape(unit.owner.name)} \{{ (int|long|double) value\(\); \}}",
        header,
    )
    return m[2] if m and "ElementType.FIELD" in m[1].strip("{}").split(", ") else ""


class _Method(NamedTuple):
    params: list[str]
    body: str


def _methods(unit: _Unit, rows: list[_Declaration], annotation: str) -> dict[str, _Method]:
    """Leave one class literal after removing accesses on class parameters."""
    if len(rows) > 128 or len({r.name for r in rows}) != len(rows):
        return {}
    references = len(re.findall(rf"\b{annotation}\s*\.\s*class\b", "\n".join(unit.lines)))
    methods = {}
    for row in rows:
        if row.kind != "function" or not unit.owner.start < row.start < row.end < unit.owner.end:
            continue
        if (
            row.tier != "treesitter"
            or row.qualified != unit.owner.qualified + "." + row.name
            or unit.depth[row.start - 1] != 1
            or unit.depth[row.end] != 1
            or row.end - row.start > 64
            or min(unit.depth[row.start : row.end]) != 2
        ):
            continue
        # A class-level check can consult the same annotation independently.
        first = unit.lines[row.start - 1].strip()
        if receiver := re.fullmatch(
            r"(?:public|private) boolean \w+\(Class<\?> (\w+)(?:, boolean \w+)?\) \{", first
        ):
            body = "\n".join(unit.lines[row.start : row.end])
            references -= len(
                re.findall(rf"(?<![\w$.]){receiver[1]}\.getAnnotation\({annotation}\.class\)", body)
            )
            continue
        if row.end - row.start > 12:
            continue
        text = " ".join(" ".join(unit.lines[row.start - 1 : row.end]).split())
        if m := re.fullmatch(r"private boolean (\w+)\(([\w, ]+)\) \{ (.+) \}", text):
            if m[1] != row.name:
                return {}
            methods[m[1]] = _Method(m[2].split(", "), m[3])
    return methods if references == 1 else {}


def _comparison(method: _Method, annotation: str, numeric: str) -> tuple[str, str] | None:
    if len(method.params) != 1 or not (
        param := re.fullmatch(rf"{annotation} (\w+)", method.params[0])
    ):
        return None
    arg = param[1]
    if direct := re.fullmatch(
        rf"return {arg} == null \|\| (\w+) ([<>]=?) {arg}\.value\(\);", method.body
    ):
        return (direct[1], direct[2]) if direct[1] != arg else None
    alias = re.fullmatch(
        rf"if \({arg} != null\) \{{ {numeric} (\w+) = {arg}\.value\(\); "
        r"return (\w+) ([<>]=?) \1; \} return true;",
        method.body,
    )
    return (alias[2], alias[3]) if alias and alias[2] not in (alias[1], arg) else None


def _follow(
    methods: dict[str, _Method], caller: _Method, name: str, numeric: str, sentinels: set[str]
) -> tuple[str, str] | None:
    """Match the reflected type to its parameter, then follow that parameter by position."""
    entry = re.fullmatch(r"Field (\w+)", caller.params[0])
    call = re.fullmatch(r"return (?:(\w+) != ([\w.]+) && )?!?(\w+)\((.+)\);", caller.body)
    if (
        len(caller.params) != 1
        or not entry
        or not call
        or (call[2] and call[2] not in sentinels)
        or not (target := methods.get(call[3]))
    ):
        return None
    args = call[4].split(", ")
    if not 1 <= len(args) == len(target.params) <= 2:
        return None
    types = []
    for arg, param in zip(args, target.params, strict=True):
        bound = re.fullmatch(rf"{entry[1]}\.getAnnotation\((\w+)\.class\)", arg)
        if not bound or not re.fullmatch(rf"{bound[1]} \w+", param):
            return None
        types.append(bound[1])
    if types.count(name) != 1:
        return None
    if len(args) == 2:
        if not target.body.startswith("return ") or not target.body.endswith(";"):
            return None
        parts = target.body.removeprefix("return ").removesuffix(";").split(" && ")
        if len(parts) != len(types):
            return None
        for param, part in zip(target.params, parts, strict=True):
            kind, value = param.split()
            if not (leaf := re.fullmatch(rf"(\w+)\({value}\)", part)) or not (
                check := methods.get(leaf[1])
            ):
                return None
            if len(check.params) != 1 or not check.params[0].startswith(kind + " "):
                return None
            if kind == name:
                target = check
    result = _comparison(target, name, numeric)
    return result if result and call[1] in (None, result[0]) else None


def _binding(
    unit: _Unit, rows: list[_Declaration], mark: _Unit, numeric: str
) -> tuple[str, str] | None:
    name = mark.owner.name
    if (
        unit.owner.kind != "class"
        or unit.imports.get(name) != mark.package
        or unit.imports.get("Field") != "java.lang.reflect"
        or not re.fullmatch(
            rf"public (?:final )?class {unit.owner.name}(?: implements [\w, ]+)? \{{",
            unit.lines[unit.owner.start - 1],
        )
    ):
        return None
    methods = _methods(unit, rows, name)
    uses = [
        m
        for m in methods.values()
        if m.params[0].startswith("Field ") and name + ".class" in m.body
    ]
    # A negative sentinel cannot match a reported nonnegative setting.
    fields = [s.strip() for depth, s in zip(unit.depth, unit.lines, strict=False) if depth == 1]
    sentinels = {
        unit.owner.name + "." + m[1]
        for s in fields
        if (
            m := re.fullmatch(rf"private static final {numeric} (\w+) = -[1-9]\d*(?:\.0)?[dL]?;", s)
        )
    }
    if len(uses) != 1 or not (result := _follow(methods, uses[0], name, numeric, sentinels)):
        return None
    field = re.compile(rf"private (?:final )?{numeric} {result[0]}(?: = [\w.]+)?;")
    return result if sum(bool(field.fullmatch(line)) for line in fields) == 1 else None


def _possible_reader(text: str) -> str:
    # Escaped identifiers can hide a rival. Never accept decoded text as proof.
    if "\\u" in text:
        text = re.sub(r"\\u+([a-fA-F0-9]{4})", lambda m: chr(int(m[1], 16)), text)
    return text if "getAnnotation" in text or "getDeclaredAnnotation" in text else ""


def field_bounds(catalog: FileCatalog, sources: Mapping[str, str]) -> dict[bytes, str]:
    """Retain only the digests of proven annotation, setting and operator combinations."""
    markers = {p for p, t in sources.items() if p.endswith(".java") and "@interface" in t}
    if not markers or "Field" in catalog._owners:
        return {}
    # Include declared and repeatable lookups when ruling out other readers.
    readers = {
        p: candidate
        for p, t in sources.items()
        if p.endswith(".java") and (candidate := _possible_reader(t))
    }
    if not readers or sum(map(len, readers.values())) > 256 * 1024:
        return {}
    rows: dict[str, list[_Declaration]] = defaultdict(list)
    for group in catalog._owners.values():
        for row in group:
            if row.path in readers:
                rows[row.path].append(row)
    result = {}
    sites = 0
    for name, group in catalog._owners.items():
        if len(group) != 1 or group[0].kind != "interface" or group[0].path not in markers:
            continue
        source = sources[group[0].path]
        sites += 1
        if sites > 32:
            return {}
        if not (mark := _unit(source, group[0])) or not (numeric := _annotation(mark)):
            continue
        paths = [p for p, t in readers.items() if name in t]
        if len(paths) != 1:
            continue
        path = paths[0]
        classes = [r for r in rows[path] if r.kind == "class"]
        if len(classes) != 1 or not (unit := _unit(sources[path], classes[0])):
            continue
        if binding := _binding(unit, rows[path], mark, numeric):
            result[_key(name, *binding, False)] = path
            if numeric == "double":
                result[_key(name, *binding, True)] = path
    return result
