"""Follow one TypeScript interface parameter's default to a sibling module."""

from __future__ import annotations

import re
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import Sentence, sentences

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_DEFAULT = r"default (?:generic )?type argument"
_BOTH = re.compile(
    rf"[Ww]here are (?:the )?([A-Z]\w*) interface and its {_DEFAULT} (?:defined|declared)\??"
)
_PRESERVES = re.compile(r" (?:keep|return|preserve|retain) ")
_SUPPLIED = re.compile(
    r" (?:that )?(?:I|you) (?:(?:pass|supply|provide)(?: in| to it)?|give (?:it|to it))$"
)
_IDENTITY = {"same", "exact", "original", "specific", "concrete", "precise"}
_VALUE = r"(unknown|any|number|string|boolean)"
_INFERRED = re.compile(
    r"(?:How|Why) does TypeScript (?:know|infer|determine) ([a-z]+(?: [a-z]+){1,5}) "
    r"I get back from ([A-Z]\w*) when I use its default (?:call )?signature"
)
_TRACE = re.compile(
    r"(?:[Ff]ollow|[Tt]race|(?P<explain>[Ss]how (?:me )?how)) "
    rf"(?:(?P<name>[A-Z]\w*)'s|its|the) {_DEFAULT} "
    r"(?(explain)leads )(?:back )?to (?:the|its) (?:declaration|definition)\b"
)
_EXTRA = re.compile(
    r" (?:(?:that|which) (?:accepts|allows|supports|permits)|allowing|permitting) "
    r"(?:extra|additional|arbitrary|other) (properties|fields|keys) "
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


def _signature(subject: str) -> str:
    words = subject.split()
    if len(words) < 4 or words[0].lower() not in ("how", "why") or words[1] != "does":
        return ""
    return _signature_name(words[3:] if words[2] == "the" else words[2:])


def _signature_name(words: list[str]) -> str:
    if words[-3:-1] in (["signature", "of"], ["signature", "for"]):
        name, modifiers = words[-1], words[:-3]
    elif len(words) >= 2 and words[-1] == "signature":
        modifiers = words[:-1]
        if modifiers[0].endswith("'s"):
            name = modifiers.pop(0)[:-2]
        elif modifiers[-1] == "call" and len(modifiers) > 1:
            name = modifiers.pop(-2)
        else:
            name = modifiers.pop()
    else:
        return ""
    allowed = {"TypeScript", "default", "generic", "call"}
    if not set(modifiers) <= allowed or len(modifiers) != len(set(modifiers)):
        return ""
    return name if re.fullmatch(r"[A-Z]\w*", name) else ""


def _argument(text: str) -> str:
    words = _SUPPLIED.sub("", text).split()
    if len(words) > 1 and words[0] in {"the", "my", "a", "an"}:
        words.pop(0)
    if len(words) > 1 and words[0] in _IDENTITY:
        words.pop(0)
    if words[:2] == ["type", "of"]:
        words = words[2:]
        if len(words) > 1 and words[0] in {"the", "my", "a", "an"}:
            words.pop(0)
    elif len(words) > 1 and words[-1] == "type":
        words.pop()
        if words and words[0].endswith("'s"):
            if len(words) > 1 and words[1] in _IDENTITY:
                words.pop(1)
            words[0] = words[0][:-2]
    return words[0] if len(words) == 1 and re.fullmatch(r"[a-z]\w*", words[0]) else ""


def _value(text: str) -> str | None:
    if not text:
        return ""
    extra = _EXTRA.match(text)
    if not extra:
        return None
    # The index records the value type. A key type cannot establish it.
    constraint = text[extra.end() :]
    if extra[1] == "keys" and "values" not in constraint.split():
        return None
    role, _, value = constraint.rpartition(" ")
    allowed = {"with", "of type"}
    if value == "values":
        role, _, value = role.rpartition(" ")
    else:
        allowed.update(
            ("with values of type", "whose values have type", "whose values are of type")
        )
    return value if role in allowed and re.fullmatch(_VALUE, value) else None


_INTRO = re.compile(
    r"(?:[Ww]alk me through|[Ss]how me|[Ee]xplain|[Dd]escribe) (?:the )?([a-zA-Z0-9_ ']+)"
    r" with (?:its|the) defaults?"
)


def _binding(trace: Sentence, signature: Sentence | None, owner: str = "") -> DefaultRequest | None:
    action = trace.action
    if not (link := _TRACE.match(action)):
        return None
    value = _value(action[link.end() :])
    if value is None:
        return None
    # A default without a signature has to supply its own owner.
    if signature is None:
        return DefaultRequest(link["name"], "", value) if link["name"] else None
    if owner:
        subject = _PRESERVES.split(signature.text, maxsplit=1)
        if (
            len(subject) != 2
            or "type" not in subject[1].split()
            or not re.fullmatch(rf"(?:How|Why) does (?:it|{owner})", subject[0])
        ):
            return None
        name, argument = owner, _argument(subject[1])
    elif inferred := _INFERRED.fullmatch(signature.text):
        # A request for a returned value alone cannot establish type identity.
        if "type" not in inferred[1].split() or _SUPPLIED.search(inferred[1]):
            return None
        name, argument = inferred[2], _argument(inferred[1])
    else:
        roles = _PRESERVES.split(signature.text, maxsplit=1)
        if len(roles) != 2:
            return None
        name, argument = _signature(roles[0]), _argument(roles[1])
    if not name or not argument or link["name"] and name != link["name"]:
        return None
    return DefaultRequest(name, argument, value)


def _request(query: str) -> DefaultRequest | None:
    if both := _BOTH.fullmatch(query):
        return DefaultRequest(both[1], "", "")
    parts = sentences(query)
    if len(parts) == 1:
        return _binding(parts[0], None)
    if len(parts) == 2:
        first, second = parts
        return _binding(first, second) or _binding(second, first)
    if len(parts) == 3 and (intro := _INTRO.fullmatch(parts[0].action)):
        if owner := _signature_name(intro[1].split()):
            return _binding(parts[2], parts[1], owner)
    return None


def default_request(query: str, catalog: FileCatalog) -> DefaultRequest | None:
    """Require a request for both ends, with no unaccounted names or clauses."""
    if len(query) > 256 or not query.isprintable() or not catalog._contracts:
        return None
    request = _request(" ".join(query.split()).removeprefix("In TypeScript, "))
    if not request:
        return None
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
        # An explicit this parameter describes the receiver, even when
        # there are also ordinary arguments in a rest parameter.
        if call and call[2] == param and call[1] != param and call[3] != "this":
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
