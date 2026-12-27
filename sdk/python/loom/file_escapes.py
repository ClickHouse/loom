"""Match character names in questions to checked and written Java escapes."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_selection import _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

# Keep the terms on either side of the character names accountable too.
_QUESTION = re.compile(
    r"(?:(?:even )?with ([a-z]{3,}) (?:escaping|mode) (?:disabled|enabled), )?"
    r"(?:(?:where does (?:the )?([a-z]+) escape|which branch escapes) "
    r"|(?:the )?([a-z]+) escapes )"
    r"(?:the )?unicode ([a-z0-9 -]+)"
    r"(?:\. (?:where|which branch) (?:handles?|escapes?)"
    r" (them|(?:those|these) (?:two )?characters))?\??",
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
    left, sep, right = text.upper().partition(" AND ")
    if not sep:
        one = _point(left)
        return (one,) if one else ()
    # Try complete character names first. A common noun can occur only
    # once in prose, as in "leftwards and rightwards arrows".
    a, b = _point(left), _point(right)
    if not a and not b and " " in right and right.endswith("S"):
        plural = right.rsplit(" ", 1)[1]
        suffix = plural[:-2] if plural.endswith("HES") else plural[:-1]
        a, b = _point(left + " " + suffix), _point(right[: -len(plural)] + suffix)
    return (a, b) if a and b and a != b else ()


class EscapeSite(NamedTuple):
    path: str
    line: int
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
    match = _QUESTION.fullmatch(query)
    if not match:
        return None
    mode, actor, subject, names, follow = match.groups()
    characters = _characters(names)
    if not characters or bool(subject) != bool(follow) or (follow and len(characters) != 2):
        return None
    return _Request(characters, actor or subject or "", mode or "")


def _statement(node: Node) -> str:
    if node.end_byte - node.start_byte > 512:
        return ""
    return (node.text or b"").decode()


_TEST = re.compile(r"\(\s*(\w+)\s*==\s*'\\u([\da-fA-F]{4})'\s*\)")
_WRITE = re.compile(r'(\w+)\s*=\s*"\\\\u([\da-fA-F]{4})"\s*;')
_MODE = re.compile(r"String\[\] (\w+) = (\w+) \? (\w+) : (\w+);")
_CHAR = re.compile(r"char (\w+) = \w+\.charAt\(\w+\);")
_VALUE = re.compile(r"String (\w+);")


def _sink(nodes: list[Node], value: str) -> bool:
    for node in nodes:
        if re.fullmatch(rf"\w+\.(?:append|write)\({re.escape(value)}\);", _statement(node)):
            return True
        # Ignore a guarded flush only when it cannot overwrite the replacement.
        if node.type != "if_statement" or not re.fullmatch(
            r"if\s*\([\w <>!=]+\)\s*\{\s*\w+\.(?:append|write)\([\w ,+-]+\);\s*\}",
            _statement(node),
        ):
            return False
    return False


def _chain(node: Node, char: str, value: str, table: str) -> Iterator[int]:
    """Require a single chain on this character, with an optional table prefix."""
    lower = 0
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
            yield int(check[2], 16)
        other = node.child_by_field_name("alternative")
        if not other:
            return
        node = other


def _mappings(block: Node, path: str) -> Iterator[tuple[bytes, EscapeSite]]:
    modes: frozenset[bytes] = frozenset()
    table = ""
    for statement in block.named_children:
        if statement.type in ("line_comment", "block_comment"):
            continue
        if statement.type == "local_variable_declaration":
            if mode := _MODE.fullmatch(_statement(statement)):
                if table or mode[3] == mode[4]:
                    return
                table = mode[1]
                modes = frozenset(sha256(w.encode()).digest() for w in _spelling(mode[2]))
            continue
        if statement.type == "expression_statement" and re.fullmatch(
            r"\w+\.(?:append|write)\('[^()]{1,2}'\);", _statement(statement)
        ):
            continue
        if statement.type != "for_statement" or not (body := statement.child_by_field_name("body")):
            return
        condition = statement.child_by_field_name("condition")
        if not condition or not re.fullmatch(r"\w+ < \w+(?:\.length\(\))?", _statement(condition)):
            return
        lines = [n for n in body.named_children if not n.is_extra]
        if (
            len(lines) >= 4
            and (char := _CHAR.fullmatch(_statement(lines[0])))
            and (value := _VALUE.fullmatch(_statement(lines[1])))
            and _sink(lines[3:], value[1])
        ):
            site = EscapeSite(path, lines[2].start_point.row + 1, modes)
            for code in _chain(lines[2], char[1], value[1], table):
                yield _key(code), site
        return


def escape_sites(
    catalog: FileCatalog, sources: Mapping[str, str]
) -> dict[bytes, EscapeSite | None]:
    """Parse possible writers once and discard the syntax tree after setup."""
    sources = {
        path: text
        for path, text in sources.items()
        if path.endswith(".java") and "'\\u" in text and '"\\\\u' in text
    }
    if not sources:
        return {}
    try:
        import tree_sitter_java
        from tree_sitter import Language, Parser
    except ImportError:
        return {}
    parser = Parser(Language(tree_sitter_java.language()))
    # An unsupported or overloaded writer must not make a competitor look unique.
    literals = Counter(
        _key(int(code, 16))
        for source in sources.values()
        for code in re.findall(r'"\\\\u([\da-fA-F]{4})"', source)
    )
    results: dict[bytes, EscapeSite | None] = {}
    for path, source in sources.items():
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
                candidates = [row for row in catalog._owners.get(name_text, ()) if row.path == path]
                if len(candidates) != 1 or not (block := method.child_by_field_name("body")):
                    continue
                row = candidates[0]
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
