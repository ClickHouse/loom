"""Relate source passages by local calls and rare shared writes and reads."""

from __future__ import annotations

import io
import re
import tokenize
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from math import sqrt
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from loom.file_passages import SECTION_LINES, _eligible

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_Span = tuple[int, int]
_Ranges = tuple[_Span, ...]
_Pair = tuple[str, str]
_Kind = Literal["typed", "named", "state", "construct"]
_SUPPORTED = (".py", ".go", ".rs", ".java", ".ts", ".js", ".mjs", ".cjs", ".mts", ".cts")
# Input byte and vocabulary budgets are checked before passages are built.
_MAX_SITES = 32_768
_MAX_LINKS = 8_192
_MAX_PAIR = 96
_MAX_OCCURRENCES = 24
_WORD = re.compile(r"[a-zA-Z_$][a-zA-Z0-9_$]{2,62}")
_TOKEN = re.compile(r'''//|/\*|"""|(?<!\w)b?r\#{0,255}"|[{}()]|["'`/;\n]|[\w$]+''')
_BLOCK = re.compile(r"/\*|\*/")
_LIFETIME = re.compile(r"'[A-Za-z_]\w*\b(?!')")
_ESCAPED = re.compile(r"""\\[\s\S]|["'`]""")
_COMPOUND = re.compile(r"[_a-z][A-Z]|[a-zA-Z]_[a-zA-Z]")
_MEMBER = re.compile(r"(?:\.|::|->)[ \t]*\Z")
_WRITE = re.compile(r"[ \t]*(?::?=|\+=|-=)(?![=>])")
_ANNOTATED = re.compile(r"[ \t]*:[ \t\w.,|\[\]]{1,60}=(?![=>])")
_DEFINITION = re.compile(r"\b(?:def|func|fn|class|function)[ \t]+\Z")
_DOTTED = re.compile(r"[ \t]*[\w.]*")


@dataclass(frozen=True, slots=True)
class Link:
    a: str
    b: str
    left: _Ranges
    right: _Ranges
    kind: _Kind
    weight: float
    symbol: bytes
    terms: frozenset[bytes]
    from_left: bool


Links = Mapping[_Pair, tuple[Link, ...]]


def covers(paths: tuple[str, ...]) -> bool:
    """Every competing implementation must have a lexical scanner."""
    eligible = [p for p in paths if _eligible(p)]
    return len(eligible) >= 2 and all(p.endswith(_SUPPORTED) for p in eligible)


def _language(path: str) -> str:
    suffix = path.rpartition(".")[2]
    return "script" if suffix.endswith(("js", "ts")) else suffix


def _span(first: int, last: int) -> _Span:
    # Each section belongs to the passage starting there and the preceding one.
    return max(0, (first - 1) // SECTION_LINES - 1), (last - 1) // SECTION_LINES + 1


class _Regions:
    """Mark comments and literals during the same scan that finds call sites.

    Zero means a comment or standalone string, one an ordinary token and
    two a literal. Only ordinary tokens count as independent body evidence.
    """

    def __init__(self, text: str) -> None:
        self.mask = bytearray(b"\1") * len(text)
        self.starts = [0, *(m.end() for m in re.finditer("\n", text))]
        self.headers = bytearray()
        self._header_start: int | None = None
        self._declaration: int | None = None

    def _mark_header(self, start: int, end: int) -> None:
        if not self.headers:
            self.headers = bytearray(len(self.mask))
        self.headers[start:end] = b"\1" * (end - start)

    def signature(self, tok: tokenize.TokenInfo, depth: int, statement: bool) -> None:
        # Keep declaration names in the ranking, but separate from body evidence.
        if statement and tok.string in ("@", "import", "from"):
            self._declaration = self.starts[tok.start[0] - 1] + tok.start[1]
        elif self._declaration is not None and (tok.type == tokenize.NEWLINE or tok.string == ";"):
            self._mark_header(self._declaration, self.starts[tok.start[0] - 1] + tok.start[1])
            self._declaration = None
        # The modifier can be separated from def by a line continuation.
        if tok.string == "async":
            start = self.starts[tok.start[0] - 1] + tok.start[1]
            self._mark_header(start, start + len(tok.string))
        if tok.string in ("def", "class"):
            self._header_start = self.starts[tok.start[0] - 1] + tok.start[1]
        elif self._header_start is not None and not depth and tok.string == ":":
            # The word scanner skips leading underscores and can split a long name.
            end = self.starts[tok.start[0] - 1] + tok.start[1]
            self._mark_header(self._header_start, end)
            self._header_start = None

    def exclude(self, tok: tokenize.TokenInfo, kind: int = 0) -> None:
        i, j = tok.start, tok.end
        a = self.starts[i[0] - 1] + i[1]
        b = self.starts[j[0] - 1] + j[1]
        self.mask[a:b] = bytes((kind,)) * (b - a)


def _python(text: str, regions: _Regions) -> Iterator[tuple[int, str, str, str]]:
    # Newer tokenizers split interpolated strings into several tokens.
    strings = 0
    start: tokenize.TokenInfo | None = None
    literal = 0
    importing = False
    statement = True
    depth = 0
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if not strings:
            regions.signature(tok, depth, statement)
        kind = tokenize.tok_name[tok.type]
        if tok.type == tokenize.COMMENT:
            regions.exclude(tok)
            continue
        if not strings and kind in ("FSTRING_START", "TSTRING_START"):
            start, literal = tok, 0 if statement else 2
        if tok.type == tokenize.STRING:
            regions.exclude(tok, 0 if statement else 2)
        if tok.type == tokenize.NEWLINE or tok.string == ";" or (not depth and tok.string == ":"):
            statement = True
        elif tok.type not in (tokenize.INDENT, tokenize.DEDENT, tokenize.NL):
            statement = False
        if kind in ("FSTRING_START", "TSTRING_START"):
            strings += 1
        elif kind in ("FSTRING_END", "TSTRING_END"):
            strings -= 1
            if not strings and start is not None:
                regions.exclude(start._replace(end=tok.end), literal)
        elif tok.type == tokenize.ERRORTOKEN:
            raise tokenize.TokenError("incomplete token", tok.start)
        elif strings:
            continue
        elif tok.string in ("(", "[", "{"):
            depth += 1
        elif tok.string in (")", "]", "}"):
            depth -= 1
        elif tok.type == tokenize.NEWLINE or tok.string == ";":
            importing = False
        elif tok.string == "import":
            importing = True
        elif not importing and tok.type == tokenize.NAME and _WORD.fullmatch(tok.string):
            line, col = tok.start
            tail = tok.line[tok.end[1] : tok.end[1] + 64]
            # Neither a keyword argument nor a conditional suite writes the field.
            if _WRITE.match(tail) or _ANNOTATED.match(tail):
                if depth or col > 80 or not _DOTTED.fullmatch(tok.line[:col]):
                    continue
                tail = "="
            yield line, tok.string, tok.line[max(0, col - 16) : col], tail


_TEMPLATE = re.compile(r"""\\[\s\S]|\$\{|[`{}"'/]""")


def _template(text: str, pos: int) -> int:
    """Skip nested script templates, including quoted braces in expressions."""
    # A zero depth reads literal text. Positive depths count expression braces.
    stack = [0]
    while mark := _TEMPLATE.search(text, pos):
        pos = mark.end()
        token = mark[0]
        if not stack[-1]:
            if token == "`":
                stack.pop()
                if not stack:
                    return pos
            elif token == "${":
                stack[-1] = 1
        elif token == "`":
            if len(stack) >= 16:
                return len(text)
            stack.append(0)
        elif token == "{":
            stack[-1] += 1
        elif token == "}":
            stack[-1] -= 1
        elif token in ("'", '"'):
            pos = _end(text, pos, token, "script")
        elif token == "/":
            if text[pos : pos + 1] not in ("/", "*"):
                return len(text)  # Division and regular expressions need a full parser.
            pos = _end(text, pos + 1, text[pos - 1 : pos + 1], "script")
        elif token.startswith(("\\", "$")):
            return len(text)
    return len(text)


def _end(text: str, pos: int, mark: str, suffix: str) -> int:
    if mark == "`" and suffix == "script":
        return _template(text, pos)
    if mark == "//":
        stop = text.find("\n", pos)
        return stop if stop >= 0 else len(text)
    if mark == "/*":
        if suffix == "go":
            # Go comments end at the first */ even when another slash precedes it.
            stop = text.find("*/", pos)
            return stop + 2 if stop >= 0 else len(text)
        depth = 1
        for m in _BLOCK.finditer(text, pos):
            if m[0] == "*/":
                depth -= 1
                if not depth:
                    return m.end()
            elif suffix == "rs":
                depth += 1
        return len(text)
    if mark.startswith(("r", "br")) or (suffix == "go" and mark == "`"):
        close = '"' + "#" * mark.count("#") if mark != "`" else mark
        stop = text.find(close, pos)
        return stop + len(close) if stop >= 0 else len(text)
    for m in _ESCAPED.finditer(text, pos):
        if m[0] == mark[0] and text.startswith(mark, m.start()):
            return m.start() + len(mark)
    return len(text)


def _words(path: str, text: str, regions: _Regions) -> Iterator[tuple[int, str, str, str]]:
    suffix = _language(path)
    if suffix == "py":
        yield from _python(text, regions)
        return
    pos, line = 0, 1
    importing = False
    module_path = False
    named_import = False
    depth = 0
    while match := _TOKEN.search(text, pos):
        token = match[0]
        pos = match.end()
        if token in ("{", "("):
            depth += 1
        elif token in ("}", ")"):
            depth -= 1
        if token in ("\n", ";"):
            # A script import can span several lines before its module specifier.
            if token == ";" or not module_path:
                named_import = module_path = importing = False
            line += token == "\n"
        elif token in ("import", "use", "package"):
            importing = True
            module_path = (
                token == "import"
                and suffix == "script"
                and not re.match(r"\s*[.(]", text[pos : pos + 64])
            )
        elif module_path and token in ("{", "}"):
            named_import = token == "{"
        elif token == "/":
            # A script slash can begin a regular expression.
            if suffix == "script":
                stop = _end(text, pos, "//", suffix)
                if (
                    "/*" in text[pos:stop]
                    or "`" in text[pos:stop]
                    or text[pos:stop].rstrip("\r").endswith("\\")
                ):
                    regions.mask[match.start() :] = bytes(len(text) - match.start())
                    return
                regions.mask[match.start() : stop] = bytes(stop - match.start())
                pos = stop
        elif suffix == "rs" and token == "'" and _LIFETIME.match(text, match.start()):
            continue
        elif token.endswith(('"', "'", "`", "/", "*")):
            if not named_import and token in ('"', "'"):
                module_path = False
            old = pos
            pos = _end(text, pos, token, suffix)
            regions.mask[match.start() : pos] = bytes([0 if token in ("//", "/*") else 2]) * (
                pos - match.start()
            )
            line += text.count("\n", old, pos)
        elif not importing and _WORD.fullmatch(token):
            i = match.start()
            prefix = text[max(0, i - 16) : i]
            tail = text[pos : pos + 64]
            if depth and token.isupper() and _WRITE.match(tail) and not _MEMBER.search(prefix):
                continue
            yield line, token, prefix, tail


def _target(
    catalog: FileCatalog,
    paths: set[str],
    direct: list[tuple[int, int, _Declaration]],
    owner: str,
    line: int,
    name: str,
) -> tuple[_Declaration, _Kind] | None:
    # An indexed edge resolves a homonym only inside the actual caller.
    choices = catalog._owners[name]
    if len(choices) > 3 or len(direct) > _MAX_OCCURRENCES:
        return None
    if any(d.path == owner and d.start == line for d in choices):
        return None
    typed = [d for start, end, d in direct if start <= line <= end]
    if typed:
        if len(typed) != 1:
            return None
        target = typed[0]
        return target, "construct" if target.kind in ("class", "struct") else "typed"
    if len(choices) != 1:
        return None
    d = choices[0]
    if (
        d.path == owner
        or d.path not in paths
        or _language(d.path) != _language(owner)
        or d.kind not in ("function", "method")
        or d.tier != "treesitter"
        or d in catalog._contracts
    ):
        return None
    return d, "named"


_READ_VALUE = re.compile(r"(?:\breturn|(?<![=!<>])=)[ \t]+\Z")
_CONST = re.compile(r"\bconst[ \t]+\Z")


def _state(path: str, name: str, prefix: str, tail: str) -> bool:
    if _MEMBER.search(prefix):
        return name.isupper() or bool(_COMPOUND.search(name))
    # Unqualified names in an argument list, import or re-export are
    # often bindings. Only use a direct assignment or return as a read.
    if not name.isupper():
        return False
    if not _WRITE.match(tail):
        if (
            _language(path) == "py"
            and re.search(r"\w\[[ \t]*\Z", prefix)
            and tail.lstrip().startswith("]")
        ):
            return True
        if not _READ_VALUE.search(prefix):
            return False
        if _language(path) == "py":
            return True
        # The name can bind the argument of a single-parameter arrow.
        # Require the end of the statement inside the lookahead.
        return _language(path) == "script" and (
            bool(re.match(r"[ \t]*[;\r\n]", tail)) or len(tail) < 64 and not tail.strip()
        )
    if _language(path) == "py":
        return not prefix
    return _language(path) == "script" and bool(_CONST.search(prefix))


def _states(
    writes: dict[str, dict[str, set[_Span]]], reads: dict[str, dict[str, set[_Span]]]
) -> Iterator[tuple[str, str, _Ranges, _Ranges, str, float]]:
    for name, owners in writes.items():
        others = reads.get(name)
        if len(owners) != 1 or not others or len(others) > 4:
            continue
        a = next(iter(owners))
        readers = len(others.keys() - {a})
        if not 1 <= readers <= 3 or len(owners[a]) > _MAX_OCCURRENCES:
            continue
        for b, sites in others.items():
            if a != b and _language(a) == _language(b) and len(sites) <= _MAX_OCCURRENCES:
                yield (
                    a,
                    b,
                    tuple(sorted(owners[a])),
                    tuple(sorted(sites)),
                    name,
                    1 / sqrt(readers),
                )


def _calls(
    catalog: FileCatalog, paths: set[str]
) -> tuple[dict[_Pair, list[tuple[int, int, _Declaration]]], dict[str, set[str]]]:
    direct: dict[_Pair, list[tuple[int, int, _Declaration]]] = defaultdict(list)
    outgoing: dict[str, set[str]] = defaultdict(set)
    for edge in catalog._links:
        c, d = edge.caller, edge.target
        if edge.kind != "calls" or c.path not in paths or d.path not in paths:
            continue
        # Count competing destinations even when their names never appear literally.
        outgoing[c.path].add(d.path)
        if d.kind in ("function", "method", "class", "struct") and d not in catalog._contracts:
            direct[c.path, d.name].append((c.start, c.end, d))
    return direct, outgoing


def build(
    catalog: FileCatalog,
    verified: Mapping[str, str],
    digest: Callable[[str], bytes],
    *,
    terms: Callable[[str], set[bytes]],
    masks: dict[str, bytearray],
    headers: dict[str, bytearray] | None = None,
) -> Links:
    """Build only from the exact source strings accepted by the passage index."""
    if not covers(tuple(m.path for m in catalog._modules)):
        return MappingProxyType({})
    paths = {m.path for m in catalog._modules if _eligible(m.path)}
    if not paths.issubset(verified):
        return MappingProxyType({})
    direct, outgoing = _calls(catalog, paths)
    symbols: dict[str, tuple[bytes, frozenset[bytes]]] = {}
    writes: dict[str, dict[str, set[_Span]]] = defaultdict(lambda: defaultdict(set))
    reads: dict[str, dict[str, set[_Span]]] = defaultdict(lambda: defaultdict(set))
    groups: dict[_Pair, set[Link]] = defaultdict(set)
    remaining = _MAX_SITES
    complete: dict[str, bytearray] = {}

    def add(
        a: str, b: str, left: _Ranges, right: _Ranges, kind: _Kind, name: str, weight: float
    ) -> None:
        if kind == "construct" and len(outgoing[a]) != 1:
            return
        from_left = a < b
        if b < a:
            a, b, left, right = b, a, right, left
        group = groups[a, b]
        if len(group) <= _MAX_PAIR:
            if name not in symbols:
                parts = frozenset(terms(name)) if kind != "state" else frozenset()
                symbols[name] = digest(name), parts
            symbol, parts = symbols[name]
            group.add(Link(a, b, left, right, kind, weight, symbol, parts, from_left))

    try:
        for path in sorted(paths):
            regions = _Regions(verified[path])
            for line, name, prefix, tail in _words(path, verified[path], regions):
                if tail.lstrip(" \t").startswith("("):
                    if name not in catalog._owners or _DEFINITION.search(prefix):
                        continue
                    result = _target(catalog, paths, direct.get((path, name), []), path, line, name)
                    if not result:
                        continue
                    target, kind = result
                    last = min(target.end, target.start + 63)
                    add(
                        path,
                        target.path,
                        (_span(line, line),),
                        (_span(target.start, last),),
                        kind,
                        name,
                        0.85 / sqrt(len(catalog._owners[name])),
                    )
                elif (
                    name not in catalog._owners
                    and not name.startswith("__")
                    and _state(path, name, prefix, tail)
                ):
                    sites = writes if _WRITE.match(tail) else reads
                    sites[name][path].add(_span(line, line))
                else:
                    continue
                remaining -= 1
                if remaining < 0:
                    return MappingProxyType({})
            complete[path] = regions.mask
            if headers is not None and regions.headers:
                headers[path] = regions.headers
    except (tokenize.TokenError, SyntaxError, RecursionError, OverflowError):
        return MappingProxyType({})
    for a, b, left, right, name, weight in _states(writes, reads):
        add(a, b, left, right, "state", name, weight)
    if sum(map(len, groups.values())) > _MAX_LINKS or any(
        len(group) > _MAX_PAIR for group in groups.values()
    ):
        return MappingProxyType({})
    # Never offer an unlinked pair just because the link budget ran out.
    masks.update(complete)
    return MappingProxyType(
        {
            pair: tuple(
                sorted(group, key=lambda e: (e.kind, e.left, e.right, e.symbol, e.from_left))
            )
            for pair, group in groups.items()
        }
    )
