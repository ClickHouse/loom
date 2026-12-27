"""Follow one TypeScript interface parameter's default to a sibling module."""

from __future__ import annotations

import re
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_DEFAULT = r"default (?:generic )?type argument"
_BOTH = re.compile(
    rf"[Ww]here are (?:the )?([A-Z]\w*) interface and its {_DEFAULT} (?:defined|declared)\??"
)
_RETURN = re.compile(
    r"(?:[Hh]ow|[Ww]hy) does (?:the )?(?:default )?([A-Z]\w*) (?:call )?signature "
    r"(?:keep|return|preserve|retain) (?:the )?(?:(?:same|exact|original|specific|concrete) )?"
    r"([a-z]+)(?: type)?(?: (?:that )?I (?:pass|supply|provide)(?: in)?)?\? "
)
_VALUE = r"(unknown|any|number|string|boolean)"
_TRACE = re.compile(
    rf"(?:[Ff]ollow|[Tt]race) (?:([A-Z]\w*)'s|its) {_DEFAULT} to (?:the|its) "
    r"(?:declaration|definition)(?: (?:that|which) (?:accepts|allows|supports) "
    r"(?:extra|additional|arbitrary|other) (?:properties|fields|keys) "
    rf"(?:with|of type) {_VALUE}(?: values)?)?[.?]?"
)


def _owner(catalog: FileCatalog, name: str) -> _Declaration | None:
    rows = catalog._owners.get(name, ())
    if len(rows) != 1 or "#" in name:
        return None
    row = rows[0]
    # The parser numbers merged declarations in source order. A second
    # signature can change the return type even if the first fits.
    if any(
        d.path == row.path and d.qualified == row.qualified + "#2"
        for d in catalog._owners.get(name + "#2", ())
    ):
        return None
    if (
        row.tier == "treesitter"
        and row.path.endswith(".ts")
        and not row.path.endswith(".d.ts")
        and row.qualified == row.path[:-3].replace("/", ".") + "::" + name
        and 1 <= row.start <= row.end <= row.start + 12
    ):
        return row
    return None


class DefaultRequest(NamedTuple):
    name: str
    argument: str
    value: str


def default_request(query: str, catalog: FileCatalog) -> DefaultRequest | None:
    """Require a request for both ends, with no unaccounted names or clauses."""
    if len(query) > 256 or not query.isascii() or not catalog._contracts:
        return None
    query = query.removeprefix("In TypeScript, ")
    if both := _BOTH.fullmatch(query):
        request = DefaultRequest(both[1], "", "")
    else:
        call = _RETURN.match(query)
        trace = _TRACE.fullmatch(query, call.end() if call else 0)
        if not trace or bool(call) == bool(trace[1]):
            return None
        request = DefaultRequest(
            call[1] if call else trace[1], call[2] if call else "", trace[2] or ""
        )
    origin = _owner(catalog, request.name)
    if not origin or origin.kind != "interface":
        return None
    # A sibling export must be possible before a deferred reader loads the checkout.
    directory = origin.path.rpartition("/")[0]
    for row in catalog._contracts:
        if (
            row.kind == "interface"
            and row.path != origin.path
            and row.path.rpartition("/")[0] == directory
            and _owner(catalog, row.name)
        ):
            return request
    return None


_IMPORT = re.compile(
    r"import (?:type )?(?:\{ *([\w$]+(?:, *[\w$]+)*) *\}|([\w$]+)) "
    r"from (['\"])([.\w/-]+)\3;?"
)
_INTERFACE = re.compile(
    r"export interface (\w+)(?:<(\w+)(?: extends (\w+))? = (\w+)>| extends (\w+))? "
    r"\{([^{}]*)\};?"
)
_CALL = re.compile(r"<(\w+) extends (\w+)>\((\w+): \1(?:, \.\.\.\w+: (?:any|unknown)\[\])?\): \1;?")
_INDEX = re.compile(rf"(?:readonly )?\[\w+: string\]: {_VALUE};?")


def _imports(lines: list[str]) -> dict[str, str] | None:
    """Only whole-line comments and simple imports. Reject aliases and hidden text."""
    imports: dict[str, str] = {}
    block = started = False
    for i, line in enumerate(lines):
        code = line.strip()
        if block or code.startswith("/*"):
            _, stop, tail = (code if block else code[2:]).partition("*/")
            if tail.strip():
                return None
            block = not stop
            lines[i] = ""
        elif code.startswith("//"):
            lines[i] = ""
        elif item := _IMPORT.fullmatch(code):
            if started or len(item[4]) > 1024:
                return None
            for name in (item[1] or item[2]).replace(" ", "").split(","):
                if name in imports:
                    return None
                imports[name] = item[4] if item[1] else ""
        elif re.search(r"['\"\x60/\\]|\bimport\b", code):
            return None
        elif code:
            started = True
    return None if block else imports


class Interface(NamedTuple):
    path: str
    base: str
    target: str
    argument: bytes
    value: bytes


def _exported(catalog: FileCatalog, name: str, path: str, lines: list[str]) -> bool:
    row = _owner(catalog, name)
    if not row or row.path != path or row.kind not in ("interface", "type"):
        return False
    header = lines[row.start - 1]
    if len(header) > 1024:
        return False
    match = re.match(r"export (interface|type) (\w+)\b", header)
    return bool(match and match[1] == row.kind and match[2] == name)


def read_interfaces(
    catalog: FileCatalog, path: str, source: str, names: set[str]
) -> dict[str, Interface]:
    """Check the indexed headers and the explicit import without retaining the source."""
    if (
        not path.endswith(".ts")
        or "export interface " not in source
        or re.search(r"\r(?!\n)|[\u2028\u2029]", source)
    ):
        return {}
    lines = source.split("\n")
    imports = _imports(lines)
    if imports is None:
        return {}
    found: dict[str, Interface] = {}
    for name in names:
        row = _owner(catalog, name)
        if not row or row.path != path or row.kind != "interface":
            continue
        span = lines[row.start - 1 : row.end]
        if (
            sum(map(len, span)) > 1024
            or not span[0].startswith("export interface ")
            or not span[-1].rstrip().endswith(("}", "};"))
        ):
            continue
        decl = _INTERFACE.fullmatch(" ".join(s.strip() for s in span if s.strip()))
        if not decl or decl[1] != name:
            continue
        param, base, target, parent, body = decl.groups()[1:]
        body = body.strip()
        if not target:
            if parent and not _exported(catalog, parent, path, lines):
                continue
            index = _INDEX.fullmatch(body)
            value = sha256(index[1].encode()).digest() if index else b""
            found[name] = Interface(path, parent or "", "", b"", value)
            continue
        dest = _owner(catalog, target)
        module = imports.get(target, "")
        directory, slash, _ = path.rpartition("/")
        if (
            not dest
            or dest.kind != "interface"
            or dest.path == path
            or not re.fullmatch(r"\./[\w-]+", module)
            or dest.path != directory + slash + module[2:] + ".ts"
            or param in (base, target)
            or target == base
            or (base and (imports.get(base) != module or not _owner(catalog, base)))
        ):
            continue
        call = _CALL.fullmatch(body)
        argument = b""
        if call and call[2] == param and call[1] != param:
            argument = sha256(call[3].encode()).digest()
        found[name] = Interface(path, base or "", target, argument, b"")
    return found


def default_paths(request: DefaultRequest, interfaces: Mapping[str, Interface]) -> tuple[str, ...]:
    origin = interfaces.get(request.name)
    if not origin or not origin.target:
        return ()
    target = interfaces.get(origin.target)
    if not target or target.target or target.base != origin.base:
        return ()
    if request.argument:
        if not origin.argument or (
            request.argument not in ("input", "argument", "parameter", "value")
            and sha256(request.argument.encode()).digest() != origin.argument
        ):
            return ()
    if request.value and sha256(request.value.encode()).digest() != target.value:
        return ()
    return origin.path, target.path
