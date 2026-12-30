"""Match character names in questions to checked and written Java escapes."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import command_text
from loom.file_selection import _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration

# Keep the terms on either side of the character names accountable too.
_MODE_CHANGE = re.compile(
    r"(?:I|we) (?:turned|switched) (?:off|on) ([a-z]{3,}) (?:escaping|mode),? (?:but|yet|and) ",
    re.I | re.ASCII,
)
_QUESTION = re.compile(
    r"(?:(?:even )?with ([a-z]{3,}) (?:escaping|mode) (?:disabled|enabled), )?"
    r"(?:(?:where does (?:the )?([a-z]+) escape|which branch escapes) "
    r"|(?:the )?([a-z]+) (still )?escapes )"
    r"(both )?(?:the )?unicode ([a-z0-9 -]+)"
    r"(?:\. ((?:where|which branch) (?:handles?|escapes?|takes care of)"
    r" (?:them|both(?: characters)?|(?:those|these) (?:two )?characters)"
    r"|(?:show (?:me )?|find |locate )the (?:branch|check) responsible))?\??",
    re.I | re.ASCII,
)


def _key(code: int) -> bytes:
    return sha256(str(code).encode()).digest()


def _point(text: str) -> bytes | None:
    try:
        char = unicodedata.lookup(text)
    except KeyError:
        return None
    return _key(ord(char)) if len(char) == 1 and ord(char) <= 0xFFFF else None


def _characters(text: str) -> tuple[bytes, ...]:
    # A single Unicode name can itself contain the word "and".
    text = text.upper()
    if one := _point(text):
        return (one,)
    left, sep, right = text.partition(" AND ")
    if not sep:
        return ()
    # A common noun can occur only once, as in "leftwards and rightwards arrows".
    right = right.removeprefix("THE UNICODE ").removeprefix("UNICODE ")
    a, b = _point(left), _point(right)
    if not a and not b and " " in right and right.endswith("S"):
        plural = right.rsplit(" ", 1)[1]
        suffix = plural[:-2] if plural.endswith("HES") else plural[:-1]
        a, b = _point(left + " " + suffix), _point(right[: -len(plural)] + suffix)
    return (a, b) if a and b and a != b else ()


class EscapeSite(NamedTuple):
    path: str
    offset: int
    mode: frozenset[bytes]


class _Request(NamedTuple):
    characters: tuple[bytes, ...]
    role: str
    mode: str

    def locate(self, sites: Mapping[bytes, EscapeSite | None]) -> str:
        first = sites.get(self.characters[0])
        if not first or any(first != sites.get(c) for c in self.characters):
            return ""
        stem = first.path.rpartition("/")[2][:-5]
        if self.role and self.role != stem and self.role.lower() not in _spelling(stem):
            return ""
        if self.mode and sha256(self.mode.lower().encode()).digest() not in first.mode:
            return ""
        return first.path


def escape_request(query: str) -> _Request | None:
    if len(query) > 256 or "unicode " not in query.lower():
        return None
    report, sep, followup = query.partition(". ")
    query = report + sep + command_text(followup)
    change = _MODE_CHANGE.match(query)
    match = _QUESTION.fullmatch(query, change.end() if change else 0)
    if not match:
        return None
    mode, actor, subject, still, both, names, follow = match.groups()
    if change:
        if mode or not subject:
            return None
        mode = change[1]
    if still and not mode:
        return None
    characters = _characters(names)
    if (
        not characters
        or bool(subject) != bool(follow)
        or ((follow or both) and len(characters) != 2)
    ):
        return None
    return _Request(characters, actor or subject or "", mode or "")


def _statement(node: Node) -> str:
    if node.end_byte - node.start_byte > 512:
        return ""
    return (node.text or b"").decode()


_TEST = re.compile(r"\(\s*(\w+)\s*==\s*'\\u([\da-fA-F]{4})'\s*\)")
_WRITE = re.compile(r'(\w+)\s*=\s*"\\\\u([\da-fA-F]{4})"\s*;')
_MODE = re.compile(r"String\[\] (\w+) = (\w+) \? (\w+) : (\w+);")
_CHAR = re.compile(r"char (\w+) = (\w+)\.charAt\((\w+)\);")
_COUNTER = re.compile(r"int (\w+) = (?:0|(\w+)\.length\(\));")
_VALUE = re.compile(r"String (\w+);")


def _sink(nodes: list[Node], value: str, char: re.Match[str], offsets: set[str]) -> bool:
    """The only bookkeeping after a write advances a flushed input range."""
    if len(nodes) not in (1, 3):
        return False
    sink = re.fullmatch(rf"(\w+)\.(?:append|write)\({value}\);", _statement(nodes[len(nodes) // 2]))
    if not sink or len(nodes) == 1:
        return bool(sink)
    source, i = char[2], char[3]
    flush = re.fullmatch(
        rf"if \((\w+) < {i}\)\s*\{{\s*{sink[1]}\.(?:append|write)\("
        rf"{source}, \1, {i} - \1\);\s*\}}",
        _statement(nodes[0]),
    )
    return bool(flush and flush[1] in offsets and _statement(nodes[2]) == f"{flush[1]} = {i} + 1;")


def _chain(node: Node, char: str, value: str, table: str) -> Iterator[int]:
    """Require a single chain on this character, with an optional table prefix."""
    lower = 0
    codes = []
    while node.type == "if_statement":
        test = node.child_by_field_name("condition")
        body = node.child_by_field_name("consequence")
        if not test or not body or body.type != "block" or not body.named_child_count:
            return
        condition = _statement(test)
        assignment = _statement(body.named_children[0])
        if table:
            bound = re.fullmatch(rf"\({char} < ([0-9]{{1,5}})\)", condition)
            if (
                not bound
                or assignment != f"{value} = {table}[{char}];"
                or body.named_child_count > 2
            ):
                return
            if body.named_child_count == 2 and not re.fullmatch(
                rf"if \({value} == null\)\s*\{{\s*continue;\s*\}}",
                _statement(body.named_children[1]),
            ):
                return
            lower = int(bound[1])
            table = ""
        else:
            check = _TEST.fullmatch(condition)
            put = _WRITE.fullmatch(assignment)
            if (
                body.named_child_count != 1
                or not check
                or not put
                or check[1] != char
                or put[1] != value
                or check[2].lower() != put[2].lower()
                or int(check[2], 16) < lower
            ):
                return
            codes.append(int(check[2], 16))
        other = node.child_by_field_name("alternative")
        if not other:
            return
        node = other
    if re.fullmatch(r"\{\s*continue;\s*\}", _statement(node)):
        yield from codes


def _reads(loop: Node, char: re.Match[str], sizes: Mapping[str, str]) -> bool:
    """Iterate over the input containing the character being compared."""
    init = loop.child_by_field_name("init")
    condition = loop.child_by_field_name("condition")
    updates = loop.children_by_field_name("update")
    if not init or not condition or len(updates) != 1:
        return False
    name, index = char[2], char[3]
    left, _, right = _statement(condition).partition(" < ")
    return (
        _statement(init) == f"int {index} = 0;"
        and _statement(updates[0]) in (index + "++", "++" + index)
        and left == index
        and (right == name + ".length()" or sizes.get(right) == name)
    )


def _mappings(block: Node, path: str) -> Iterator[tuple[bytes, EscapeSite]]:
    modes: frozenset[bytes] = frozenset()
    table = ""
    sizes: dict[str, str] = {}
    offsets: set[str] = set()
    for statement in block.named_children:
        if statement.type in ("line_comment", "block_comment"):
            continue
        if statement.type == "local_variable_declaration":
            if mode := _MODE.fullmatch(_statement(statement)):
                if table or mode[3] == mode[4]:
                    return
                table = mode[1]
                modes = frozenset(sha256(w.encode()).digest() for w in _spelling(mode[2]))
            elif counter := _COUNTER.fullmatch(_statement(statement)):
                if counter[2]:
                    sizes[counter[1]] = counter[2]
                else:
                    offsets.add(counter[1])
            else:
                return
            continue
        if statement.type == "expression_statement" and re.fullmatch(
            r"\w+\.(?:append|write)\('[^()]{1,2}'\);", _statement(statement)
        ):
            continue
        if statement.type != "for_statement" or not (body := statement.child_by_field_name("body")):
            return
        lines = [n for n in body.named_children if not n.is_extra]
        if (
            len(lines) >= 4
            and (char := _CHAR.fullmatch(_statement(lines[0])))
            and _reads(statement, char, sizes)
            and (value := _VALUE.fullmatch(_statement(lines[1])))
            and _sink(lines[3:], value[1], char, offsets)
        ):
            site = EscapeSite(path, lines[2].start_byte, modes)
            for code in _chain(lines[2], char[1], value[1], table):
                yield _key(code), site
        return


def escape_sites(
    catalog: FileCatalog, sources: Mapping[str, str]
) -> dict[bytes, EscapeSite | None]:
    """Parse possible writers once and discard the syntax tree after setup."""
    sources = {
        path: text for path, text in sources.items() if path.endswith(".java") and '"\\\\u' in text
    }
    if not any("'\\u" in text for text in sources.values()):
        return {}
    try:
        import tree_sitter_java
        from tree_sitter import Language, Parser

        parser = Parser(Language(tree_sitter_java.language()))
    except (ImportError, OSError, TypeError, ValueError):
        # The optional parser and grammar may be absent or binary incompatible.
        return {}
    # Translation precedes tokenization in Java. Escapes for comment or string
    # delimiters and newlines can change what the parser sees as executable.
    if any(
        re.search(r"(?<!\\)(?:\\\\)*\\u+00(?:0[aAdD]|22|27|2[aAfF]|5[cC])", t)
        for t in sources.values()
    ):
        return {}
    # Count written values even when a rival compares a numeric code or a
    # raw character. An incomplete prefix may be assembled in another writer.
    if any(re.search(r'"\\\\u[0-9a-fA-F]{0,3}"', text) for text in sources.values()):
        return {}
    literals = Counter(
        _key(int(code, 16))
        for source in sources.values()
        for code in re.findall(r'"\\\\u([0-9a-fA-F]{4})"', source)
    )
    # Group once. A class can have many overloads of the same method.
    indexed: dict[tuple[str, str], _Declaration | None] = {}
    for name_key, rows in catalog._owners.items():
        for decl in rows:
            if decl.path in sources:
                entry = (decl.path, name_key)
                indexed[entry] = None if entry in indexed else decl
    results: dict[bytes, EscapeSite | None] = {}
    for path, source in sources.items():
        if "'\\u" not in source:
            continue
        root = parser.parse(source.encode()).root_node
        if root.has_error:
            return {}
        owner = path.rpartition("/")[2][:-5]
        for cls in root.named_children:
            if (
                cls.type != "class_declaration"
                or not (name := cls.child_by_field_name("name"))
                or _statement(name) != owner
            ):
                continue
            if not (body := cls.child_by_field_name("body")):
                continue
            for method in body.named_children:
                if method.type != "method_declaration" or not (
                    ident := method.child_by_field_name("name")
                ):
                    continue
                name_text = _statement(ident)
                row = indexed.get((path, name_text))
                if not row or not (block := method.child_by_field_name("body")):
                    continue
                if (
                    row.tier == "treesitter"
                    and row.kind == "function"
                    and row.qualified.endswith("::" + owner + "." + name_text)
                    and (row.start, row.end)
                    == (method.start_point.row + 1, method.end_point.row + 1)
                ):
                    for key, site in _mappings(block, path):
                        results[key] = site if literals[key] == 1 else None
    return results
