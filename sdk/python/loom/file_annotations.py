"""Locate a numeric bound consumed through a Java field annotation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal
from hashlib import sha256
from itertools import accumulate
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import location_request, sentences

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


_NUMBER = r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?"
_MARK = re.compile(rf"@([A-Z][a-zA-Z0-9]*)(?:\(({_NUMBER})\))?")
_FIELD = r"(?:(?i:an?|the|my) )?(?:fields? (?:annotated with|marked(?: with)?|with) @|@ fields?)"
_PRESENT = {"included", "present", "visible", "appears", "appear"}
_CHANGE = re.compile(rf"(?i:setting) (?:the )?([a-z][a-zA-Z]*) to (?:exactly )?({_NUMBER}) ")
_AMOUNT = re.compile(rf"(?i:an?) ([a-z][a-zA-Z]*) of ({_NUMBER}) ")
_RESULT = re.compile(
    rf"(?:causes {_FIELD} to|makes {_FIELD}) (appear|disappear)"
    rf"|leaves {_FIELD} (hidden|visible|missing|present|excluded|included)"
)
_EFFECT = re.compile(
    rf"{_FIELD} (?:(?:is|gets) )?"
    r"(missing|omitted|excluded|skipped|hidden|disappears|included|present|visible|appears)"
)
_SETTING = re.compile(
    rf"(?i:at|when|with|if) (?:the )?(?:configured )?([a-z][a-zA-Z]*) "
    rf"(?:(?:is|(?:is )?(?:set|configured) to) )?(?:exactly )?({_NUMBER})"
)
_ASK = re.compile(
    r"(?i:where is|where(?= (?:[a-z]+ ){1,9}is (?:made|checked|enforced))|"
    r"where does (?:the code|it) (?:make|check|enforce)|"
    r"where does the (?-i:(?P<property>[a-z][a-zA-Z]*)) check (?:make|enforce)|"
    r"(?:which|what) (?-i:(?P<subject>[a-z][a-zA-Z]*)) check (?:makes|enforces)|"
    r"(?:which|what) (?:check|rule|function|method|code|line) (?:makes|checks|enforces)) "
    r"(?:(?:the|an?|(?P<reference>this|that)) )?"
)
_BOUND = re.compile(
    r"(?:(exclusive|inclusive) )?(upper|lower) (?:([a-z][a-zA-Z]*) )?(?:bound|limit)"
    r"(?: (?:on|for) ([a-z][a-zA-Z]*))?(?: (?:is )?(?:made|checked|enforced))?"
    r"(?: (?:as )?(exclusive|inclusive))?"
)
_TARGET = re.compile(rf"(?i:for|on) {_FIELD}$")
_SETTER = re.compile(rf"(?i:with|using|after) ([A-Z]\w*\.set[A-Z]\w*)\(({_NUMBER})\)")
_DECISION = (
    r"(?:which|what) (?:boundary|bound|limit|endpoint) "
    r"(?:is (?:inclusive|exclusive)|(?:includes|excludes) (?:the )?field)"
)
_RANGE = re.compile(
    r"(?:where are (?:the |these |both )?(?:boundary |range )?(?:comparisons|checks|predicates)"
    rf"(?: (?:made|performed)| that (?:decide|determine) {_DECISION})?"
    r"|(?:which|what) (?:method|function|code|rule) "
    rf"(?:(?:decides|determines) {_DECISION}|(?:checks|enforces|compares) "
    r"(?:the|both|these) (?:bounds|limits|boundaries|endpoints)))",
    re.I,
)


_QUALIFIER = r"(?:inclusive|exclusive) (?:upper|lower) (?:[a-z]+ )?(?:bound|limit)"
_SUBJECT = rf"(?:the )?(?:{_QUALIFIER} )?(?:annotation )?@\w+(?: annotation)?"
_DESCRIPTION = rf"(?: for (?:an? |the )?{_QUALIFIER}|, (?:an? |the )?{_QUALIFIER},)"
_NAMED = rf"{_SUBJECT}{_DESCRIPTION}?"
_DECLARATION = re.compile(
    rf"(?:where (?:is {_NAMED}|{_NAMED} is) (?:declared|defined)"
    rf"|(?:which|what) (?:java )?(?:file|class) (?:declares|defines) {_SUBJECT})"
    r"(?:(?:, | (?:for|as|with) )[\w ]+)?",
    re.I,
)


def _asks_for_declaration(query: str) -> bool:
    parts = sentences(query)
    if len(parts) != 1:
        return False
    action = re.sub(r"^(?:show|tell) me ", "", parts[0].action, flags=re.I)
    request = location_request(action)
    return bool(request and not request.report and _DECLARATION.fullmatch(request.action))


def _range_report(text: str) -> str:
    parts = sentences(text)
    if len(parts) == 2:
        for action, report in (parts, parts[::-1]):
            if not report.asked and _RANGE.fullmatch(action.action.removeprefix("tell me ")):
                return report.text
    return ""


def names_annotation(query: str, paths: tuple[str, ...]) -> bool:
    """An annotation declaration alone cannot establish its boundary predicate."""
    if not paths or "@" not in query or len(query) > 256:
        return False
    markers = {name + ".java" for name in re.findall(r"@([A-Z]\w*)", query)}
    if query.count("@") == 2 and (report := _range_report(query)):
        if api := _SETTER.match(report):
            markers.add(api[1].partition(".")[0] + ".java")
    elif (
        not re.search(r"\b(?:upper|lower) (?:[a-z]+ )?(?:bound|limit)\b", query, re.I)
        or not re.search(r"\b(?:inclusive|exclusive)\b", query, re.I)
        or _asks_for_declaration(query)
    ):
        return False
    return any(path.rsplit("/", 1)[-1] in markers for path in paths)


def _key(name: str, prop: str, operator: str, decimal: bool) -> bytes:
    return sha256(f"{name}:{prop}:{operator}:{decimal}".encode()).digest()


def _observation(report: str, mode: str, value: str) -> str:
    """Require the observed direction at exactly the annotation's threshold."""
    if not value:
        return ""
    if setting := _CHANGE.match(report) or _AMOUNT.match(report):
        effect = _RESULT.fullmatch(report, setting.end())
    elif setting := _SETTING.match(report):
        if not report.startswith(", ", setting.end()):
            return ""
        effect = _EFFECT.fullmatch(report, setting.end() + 2)
    elif effect := _EFFECT.match(report):
        if not report.startswith(" ", effect.end()):
            return ""
        setting = _SETTING.fullmatch(report, effect.end() + 1)
    else:
        return ""
    if not setting or not effect or Decimal(value) != Decimal(setting[2]):
        return ""
    present = any(word in _PRESENT for word in effect.groups())
    return setting[1] if present == (mode == "inclusive") else ""


def _constraint(report: str, action: str, name: str, value: str) -> bytes | None:
    if not (ask := _ASK.match(action)):
        return None
    check = action[ask.end() :]
    if target := _TARGET.search(check):
        if report or not check[: target.start()].endswith(" "):
            return None
        report, check = target[0], check[: target.start() - 1]
    if not (match := _BOUND.fullmatch(check)):
        return None
    first, side, inline, target_prop, last = match.groups("")
    properties = [p for p in (inline, target_prop, ask["property"], ask["subject"]) if p]
    if bool(first) == bool(last) or len(properties) > 1:
        return None
    mode = first or last
    prop = properties[0] if properties else ""
    if _TARGET.fullmatch(report):
        if not prop or ask["reference"]:
            return None
    else:
        measured = _observation(report, mode, value)
        if not measured or (prop and prop != measured):
            return None
        prop = measured
    operator = "<" if side == "upper" else ">"
    return _key(name, prop, operator + ("=" if mode == "inclusive" else ""), "." in value)


def _range_key(included: str, excluded: str, prop: str, decimal: bool) -> bytes:
    return _key(included + "+" + excluded, prop, "range", decimal)


def _declared(name: str, kind: str, catalog: FileCatalog) -> bool:
    rows = catalog._matches(name)
    return (
        len(rows) == 1
        and rows[0].kind == kind
        and rows[0].path.endswith(".java")
        and rows[0].tier == "treesitter"
    )


def _range_request(report: str, markers: list[re.Match[str]], catalog: FileCatalog) -> bytes | None:
    """Match both observations at equality. Only the source can supply the two directions."""
    setting, _, observations = report.partition(", ")
    if api := _SETTER.fullmatch(setting):
        if not _declared(api[1], "function", catalog):
            return None
        prop, measured = api.groups()
    elif configured := _SETTING.fullmatch(setting):
        prop, measured = configured.groups()
    else:
        return None
    clauses = re.split(r",? (?:but|while|whereas) ", observations)
    if len(clauses) != 2:
        return None
    clauses[1] = re.sub(r"^one ", "a field ", clauses[1])
    outcomes = {}
    for marker, clause in zip(markers, clauses, strict=True):
        name, value = marker.groups()
        if (
            not value
            or Decimal(value) != Decimal(measured)
            or not (effect := _EFFECT.fullmatch(clause))
        ):
            return None
        outcomes[effect[1] in _PRESENT] = name
    if len(set(outcomes.values())) != 2:
        return None
    decimal = "." in measured or any("." in m[2] for m in markers)
    return _range_key(outcomes[True], outcomes[False], prop, decimal)


def bound_request(query: str, catalog: FileCatalog) -> bytes | None:
    if len(query) > 256 or query.count("@") not in (1, 2):
        return None
    markers = list(_MARK.finditer(query))
    if len(markers) != query.count("@") or not all(
        _declared(m[1], "interface", catalog) for m in markers
    ):
        return None
    # Keep the marker's position while checking its role in the question.
    text = _MARK.sub("@", query)
    if len(markers) == 2:
        return _range_request(_range_report(text), markers, catalog)
    name, value = markers[0].groups("")
    parts = sentences(text)
    if len(parts) == 2:
        left, right = parts
        if _ASK.match(right.action.removeprefix("tell me ")):
            left, right = right, left
        if right.asked:
            return None
        return _constraint(right.text, left.action.removeprefix("tell me "), name, value)
    request = location_request(text)
    return _constraint(*request, name, value) if request else None


class _Unit(NamedTuple):
    package: str
    imports: dict[str, str]
    lines: list[str]
    depth: list[int]
    owner: _Declaration

    def fields(self) -> list[str]:
        return [s.strip() for d, s in zip(self.depth, self.lines, strict=False) if d == 1]

    def contains(self, row: _Declaration) -> bool:
        return (
            row.kind == "function"
            and row.tier == "treesitter"
            and row.qualified == self.owner.qualified + "." + row.name
            and self.owner.start < row.start < row.end < self.owner.end
            and self.depth[row.start - 1] == self.depth[row.end] == 1
            and row.end - row.start <= 64
        )


# Keep line coordinates. Outside comments, strings, character literals, and
# Unicode escapes can change the apparent boundaries of a declaration.
_SKIP = re.compile(r"""//[^\n]*|/\*.*?\*/|/\*|("[^"\\\n]*")|["']""", re.S)


def _unit(text: str, owner: _Declaration, *, setter: bool = False) -> _Unit | None:
    if (
        len(text) > (64 if setter else 32) * 1024
        or "\\u" in text
        or "\r" in text.replace("\r\n", "")
        or (setter and '"""' in text)
    ):
        return None
    if any(m[0] in ('"', "'", "/*") or (m[1] and not setter) for m in _SKIP.finditer(text)):
        return None
    # A setter guard can throw with a string message. Preserve a non-identifier token.
    lines = _SKIP.sub(lambda m: "#" if m[1] else " " + "\n" * m[0].count("\n"), text).split("\n")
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
        if not unit.contains(row) or min(unit.depth[row.start : row.end]) != 2:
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
) -> tuple[str, str, str] | None:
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
    fields = unit.fields()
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
    if sum(bool(field.fullmatch(line)) for line in fields) != 1:
        return None
    return *result, uses[0].body


def _possible_reader(text: str) -> str:
    # Escaped identifiers can hide a rival. Never accept decoded text as proof.
    if "\\u" in text:
        text = re.sub(r"\\u+([a-fA-F0-9]{4})", lambda m: chr(int(m[1], 16)), text)
    return text if "getAnnotation" in text or "getDeclaredAnnotation" in text else ""


def _update(unit: _Unit, row: _Declaration, numeric: str) -> tuple[str, str] | None:
    if not unit.contains(row) or row.end - row.start > 12:
        return None
    text = " ".join(" ".join(unit.lines[row.start - 1 : row.end]).split())
    signature = re.fullmatch(
        rf"(?:@\w+ )*public (?:void|{unit.owner.name}) {row.name}\({numeric} (\w+)\) \{{ "
        r"(?:if \(([^;{}]+)\) \{ throw new \w+\([^;{}]*\); \} )?(.+) \}",
        text,
    )
    if not signature:
        return None
    arg, guard, body = signature.groups()
    # The report only accepts finite, nonnegative settings.
    invalid = rf"{arg} < 0(?:\.0+)?[dL]?|Double\.is(?:NaN|Infinite)\({arg}\)"
    if guard and not all(re.fullmatch(invalid, term) for term in guard.split(" || ")):
        return None
    return arg, body


def _setter(
    catalog: FileCatalog, sources: Mapping[str, str], unit: _Unit, prop: str, numeric: str
) -> str:
    """Follow a numeric setter directly or through one update of a typed field."""
    method = "set" + prop[0].upper() + prop[1:]
    rows = catalog._owners.get(method, ())
    if len(rows) != 1 or not rows[0].path.endswith(".java"):
        return ""
    row = rows[0]
    name = row.path.rsplit("/", 1)[-1][:-5]
    types = [d for d in catalog._owners.get(name, ()) if d.kind == "class"]
    if (
        len(types) != 1
        or types[0].path != row.path
        or not (api := _unit(sources[row.path], types[0], setter=True))
        or not (update := _update(api, row, numeric))
    ):
        return ""
    arg, body = update
    if api.owner.path != unit.owner.path:
        receiver = unit.owner.name
        call = re.fullmatch(rf"(\w+) = \1\.(\w+)\({arg}\);(?: return this;)?", body)
        if not call or api.imports.get(receiver) != unit.package:
            return ""
        field = re.compile(
            rf"(?:private )?{receiver} {call[1]}(?: = (?:new {receiver}\(\)|{receiver}\.\w+))?;"
        )
        targets = catalog._matches(receiver + "." + call[2])
        if (
            sum(bool(field.fullmatch(s)) for s in api.fields()) != 1
            or len(targets) != 1
            or not (update := _update(unit, targets[0], numeric))
        ):
            return ""
        arg, body = update
    direct = rf"this\.{prop} = {arg};(?: return this;)?"
    clone = rf"{unit.owner.name} (\w+) = clone\(\); \1\.{prop} = {arg}; return \1;"
    return name + "." + method if re.fullmatch(direct + "|" + clone, body) else ""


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
    predicates: dict[tuple[str, str, str, str], tuple[str, str]] = {}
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
        if not (binding := _binding(unit, rows[path], mark, numeric)):
            continue
        prop, operator, caller = binding
        # Independent checks in the same class need not enforce the same interval.
        key = path, numeric, prop, caller
        peer, other = predicates.setdefault(key, (name, operator))
        formats = (False, True) if numeric == "double" else (False,)
        for decimal in formats:
            result[_key(name, prop, operator, decimal)] = path
        if {operator, other} not in ({"<", ">="}, {"<=", ">"}):
            continue
        first, second = (name, peer) if "=" in operator else (peer, name)
        setter = _setter(catalog, sources, unit, prop, numeric)
        for decimal in formats:
            result[_range_key(first, second, prop, decimal)] = path
            if setter:
                result[_range_key(first, second, setter, decimal)] = path
    return result
