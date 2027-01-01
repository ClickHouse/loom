"""Compact action words, compounds, adjacent words and numbers for passage ranking."""

from __future__ import annotations

import ast
import re
import unicodedata
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from loom import file_passage_links as connections
from loom import file_passages as passages
from loom.file_behaviors import _parser
from loom.file_intent import coordinated_actions
from loom.file_local_calls import source_tree
from loom.file_options import _items, _text
from loom.file_options import _nodes as _descendants
from loom.file_selection import _ordered_anchors
from loom.file_validators import _bindings

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog

_STOP = frozenset(
    """a about all am an and any are as at be been but by can could did do does down each every
    for from had has have he her here how i if in into is it its just may me might more most must
    my of on one or other our out should so some still than that the their them then there these
    they this those to too two up us was we were what when where which while who why will with
    would you your find locate code file files function functions method implementation implemented
    run runs written used using let var type public static const private self void fn func package
    return import new def""".split()
)
_WORD = re.compile(r"[A-Za-z]\w{0,63}|\d{2,12}\b")
_PLACEHOLDER = re.compile(r"(?<![\w$])\$[0-9]+(?![\w$]|[.,][0-9])")
_REGEX_PUNCTUATION = re.compile(
    r"\\([\\$.,\[\]])"  # Escaped punctuation, including paired backslashes.
    r"|\\(?:[bfnrtvsW]|0(?![0-9])|c[A-Za-z])"
    r"|\[(?:\\.|[^\\\]])*\]"  # A character class matches one character.
    r"|\$"
)
_QUALIFIED_NAME = re.compile(r"(?<![\w.:])(?:[^\W\d]\w*(?:\.|::))+[^\W\d]\w*")
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[A-Z]+|\d+")
_CONTROL = re.compile(
    r"\b(?:return|throw|raise|except|switch|case|if|else|for|while|match|yield|catch|try|"
    r"defer|await|panic|assert)\b|=>"
)
# Only reserved control words can activate a window. The file-level
# weight also uses soft keywords that can be ordinary parameter names.
_COMMON = frozenset({"if", "else", "for", "return"})
_PYTHON = _COMMON | {"while", "yield", "try", "except", "raise", "assert", "await"}
_GO = _COMMON | {"switch", "case", "defer"}
_RUST = _COMMON | {"match", "while", "await"}
_BRACES = _COMMON | {"while", "switch", "case", "throw", "try", "catch"}
_JAVA = _BRACES | {"assert"}
_ACTIVE = {".py": _PYTHON, ".go": _GO, ".rs": _RUST, ".java": _JAVA}
_TYPESCRIPT = (".ts", ".mts", ".cts")
_ROLE_CALL = re.compile(rb"tor(?=[ \t]*[(<])", re.I)
_CALL_OR_WRITE = re.compile(rb"[\w$](?=[ \t]*(?:[(<]|=(?!=)))")
_CALLEE = {
    "call": "function",
    "call_expression": "function",
    "new_expression": "constructor",
    "method_invocation": "name",
    "object_creation_expression": "type",
}
_MEMBER = {
    "attribute": "attribute",
    "member_expression": "property",
    "selector_expression": "field",
}
_ROUTINES = {
    "function_definition",
    "function_declaration",
    "function_expression",
    "generator_function",
    "generator_function_declaration",
    "method_definition",
    "method_declaration",
    "constructor_declaration",
    "lambda",
    "lambda_expression",
    "arrow_function",
    "func_literal",
}


_TRANSFER = 2
# A bare return or a constant status does not establish data flow.
_RESULT = re.compile(r"[ \t]+(?!(?:None|True|False|null|nil|true|false|undefined)\b)[A-Za-z_]\w*")
_VALUE = re.compile(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)[ \t]*(;?)[ \t]*(#.*)?\r?$")
_RETURN = re.compile(r"([ \t]*)(?:return|yield)[ \t]+")
_RETURN_LINE = re.compile(r"(?m)^[ \t]+(?:return|yield)[ \t]+\w")
# Python normalizes identifiers that contain characters outside \w.
# Leave those and parentheses around an assigned field to the parser.
_FIELD_NAME = r"[\w\x80-\U0010ffff]+"
_RESULT_FIELD = re.compile(
    r"(?m)(?:^[ \t]*(?:return|yield)[ \t]+|=[ \t\f(]*)"
    rf"{_FIELD_NAME}[ \t\f)]*\.[ \t\f]*{_FIELD_NAME}[ \t\f)]*(?:[.;#\r\\]|$)"
)
_OPERAND = r"[A-Za-z_]\w{0,63}(?:\.[A-Za-z_]\w{0,63}){0,3}"
_CONDITION = re.compile(
    r"^\s*(?:if|elif|while|(?:}\s*)?else\s+if)\b(?:\s*\()?[^(){}:;]+(?:\)\s*)?[:{]"
)
# A newline can continue the right operand with a subscript or member.
_COMPARISON = re.compile(
    rf"(?:\b(?:if|elif|while|and|or)\b|&&|\|\|)[ \t]*\(?[ \t]*"
    rf"({_OPERAND})[ \t]*[<>]=?[ \t]*({_OPERAND})(?=[ \t]*(?:[):{{]|&&|\|\||\b(?:and|or)\b))"
)
_MAX_TOKENS = 524_288
EXTRA_PARSE_BYTES = 256 * 1024
_MAX_FEATURES = 131_072
_MAX_LINE = 2048
_MAX_NODES = 30_000
_MEMO_WORDS = 4096
_Spelling = tuple[str, tuple[str, ...]]
_MODIFIER = {":": 0.35, "@": 1.35, "#": 0.45}
_Digest = Callable[[str], bytes]
_ActionUse = tuple[bytes, int, Literal["call", "input", "write"]]


def _base(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "is", "us")):
        word = word[:-1]
    for suffix in ("ization", "ation", "ing", "ed", "ly"):
        if word.endswith(suffix) and len(word) >= len(suffix) + 3:
            word = word[: -len(suffix)]
            if (
                suffix in ("ed", "ing")
                and len(word) > 3
                and word[-1] == word[-2]
                and word[-1] in "bdgmnprt"
            ):
                word = word[:-1]
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def _parts(word: str) -> tuple[str, ...]:
    return tuple(
        _base(k) for t in _PART.findall(word) if len(k := t.lower()) > 1 and k not in _STOP
    )


def _tokens(line: str, memo: dict[str, _Spelling]) -> Iterator[tuple[str, int]]:
    previous = ""
    for match in _WORD.finditer(line, 0, _MAX_LINE):
        word = match[0]
        start = match.start()
        if word[0].isdigit():
            yield "#" + word, start
            continue
        cached = memo.get(word)
        if cached is None:
            if len(memo) >= _MEMO_WORDS:
                memo.clear()
            exact = "@" + word.lower() if "_" in word or any(c.isupper() for c in word[1:]) else ""
            cached = memo[word] = (exact, _parts(word))
        name, parts = cached
        if name:
            yield name, start
        for part in parts:
            if previous and part != previous:
                yield ":" + previous + " " + part, start
            yield part, start
            previous = part


def terms(name: str, digest: _Digest) -> set[bytes]:
    return {digest(t) for t in _parts(name)}


def role_terms(text: str, digest: _Digest) -> tuple[tuple[bytes, bytes], ...]:
    """Keep a role such as selector separate from the operation selection in the ranking."""
    return tuple(
        (digest(_base(word)), digest(_base(word[:-3] + "or")))
        for part in _PART.findall(text)
        if (word := part.lower().removesuffix("s")).endswith("tion") and len(word) >= 7
    )


def _invocation(node: Node) -> Node | None:
    if node.type not in (
        "identifier",
        "property_identifier",
        "field_identifier",
        "type_identifier",
    ):
        return None
    parent = node.parent
    if parent and (member := _MEMBER.get(parent.type)):
        if parent.child_by_field_name(member) != node:
            return None
        node, parent = parent, parent.parent
    # Java names the constructed type before its type arguments and after its qualifier.
    if parent and parent.type == "scoped_type_identifier" and not node.next_named_sibling:
        node, parent = parent, parent.parent
    if parent and parent.type == "generic_type" and not node.prev_named_sibling:
        node, parent = parent, parent.parent
    if not parent or not (field := _CALLEE.get(parent.type)):
        return None
    return parent if parent.child_by_field_name(field) == node else None


def _root(path: str, source: bytes) -> Node | None:
    extension = path[path.rfind(".") :]
    if extension in (*_TYPESCRIPT, ".js", ".mjs", ".cjs"):
        extension = ".ts"
    if not (parser := _parser(extension)):
        return None
    try:
        root = parser.parse(source).root_node
    except (ValueError, OverflowError):
        return None
    return None if root.has_error or root.descendant_count > _MAX_NODES else root


def _nodes(path: str, source: bytes, candidates: re.Pattern[bytes]) -> Iterator[Node]:
    # Parsing is unnecessary when no name has the requested suffix.
    if not candidates.search(source) or not (root := _root(path, source)):
        return
    for match in candidates.finditer(source):
        node = root.descendant_for_byte_range(*match.span())
        if node and node.end_byte == match.end():
            yield node


def _routine(node: Node) -> Node | None:
    """Find the nearest routine body without crossing a class or a signature."""
    while parent := node.parent:
        if parent.type in _ROUTINES:
            return parent if parent.child_by_field_name("body") == node else None
        if parent.type in ("class_definition", "class_body"):
            break
        node = parent
    return None


def _placeholders(question: str) -> set[str]:
    names = set(_PLACEHOLDER.findall(question))
    return names if len(names) > 1 else set()


def _query_words(text: str, placeholders: set[str]) -> set[str]:
    # A multi-digit placeholder is not evidence for the same number in a calculation.
    if placeholders:
        text = _PLACEHOLDER.sub(" ", text)
    return {word for word, _ in _tokens(text, {})}


def _literal_arguments(root: Node) -> Iterator[tuple[Node, Node]]:
    # Keep the owner on the way down. A chain of calls can be as deep as the file is long.
    stack: list[tuple[Node, Node | None]] = [(root, None)]
    while stack:
        node, owner = stack.pop()
        if node.type in _ROUTINES:
            if body := node.child_by_field_name("body"):
                stack.append((body, node))
            continue
        if node.type in ("class_definition", "class_body"):
            owner = None
        children = _items(node)
        stack.extend((child, owner) for child in children)
        if owner and node.type in ("arguments", "argument_list"):
            for child in children:
                if child.type in (
                    "string",
                    "regex",
                    "template_string",
                    "string_literal",
                    "raw_string_literal",
                    "interpreted_string_literal",
                ):
                    yield owner, child


def _literal_placeholders(node: Node) -> list[str]:
    text = _text(node)
    if node.type == "regex":
        # A word boundary consumes no characters, even beside an identifier.
        text = _REGEX_PUNCTUATION.sub(lambda m: "" if m[0] == r"\b" else m[1] or " ", text)
    return _PLACEHOLDER.findall(text)


def _placeholder_group(
    root: Node | None, lines: list[str], names: set[str]
) -> tuple[Node | None, tuple[int, ...]]:
    """Find the first complete set of literal arguments within three lines of one routine."""
    if not names or root is None or root.descendant_count > _MAX_NODES:
        return None, ()
    literals = []
    for owner, node in _literal_arguments(root):
        row = node.start_point.row
        if (
            row != node.end_point.row
            or len(lines[row]) > _MAX_LINE
            or "$" not in lines[row]
            or any(
                c.type in ("interpolation", "template_substitution") for c in node.named_children
            )
            or not lines[row].strip().replace("\t", "").isprintable()
        ):
            continue
        found = names.intersection(_literal_placeholders(node))
        if found:
            literals.append((node.end_byte, owner, row, found))
    # Routines on one line compete in the order their arguments complete the group.
    uses: dict[tuple[Node, int], set[str]] = defaultdict(set)
    selected = None
    rows: tuple[int, ...] = ()
    for _, owner, end, found in sorted(literals, key=lambda hit: hit[0]):
        # Later arguments in the winning routine on this line can replace earlier rows.
        if rows and end != rows[-1]:
            break
        if selected is not None and owner != selected:
            continue
        uses[owner, end].update(found)
        seen: set[str] = set()
        numbers = []
        for i in range(end, end - 3, -1):
            if (here := uses.get((owner, i))) and here - seen:
                numbers.append(i)
                seen.update(here)
                if seen == names:
                    # The first and last rows can already cover the middle row's names.
                    if len(numbers) == 3 and here | uses[owner, end] == names:
                        numbers.pop(1)
                    selected, rows = owner, tuple(reversed(numbers))
                    break
    return selected, rows


def _nested(fn: Node) -> bool:
    # Even a method on a local class can capture an enclosing parameter.
    parent = fn.parent
    while parent:
        if parent.type in _ROUTINES:
            return True
        parent = parent.parent
    return False


def _binding_key(text: str) -> str:
    # Script identifiers can contain escapes. Bound normalization work on
    # long combining sequences before checking for Python aliases.
    if "\\" in text:
        return ""
    if text.isascii():
        return text
    return unicodedata.normalize("NFKC", text) if len(text) < 512 else ""


def _sole_use(scope: Node, name: str) -> Node | None:
    """An equivalent spelling can hide a binding. Only an exact use can prove a call."""
    if not name or _binding_key(name) != name:
        return None
    found = None
    for node in _descendants(
        scope, "identifier", "type_identifier", "shorthand_property_identifier_pattern"
    ):
        text = _text(node)
        key = _binding_key(text)
        if not key:
            return None
        if key == name:
            if found is not None or text != name:
                return None
            found = node
    return found


def _local_write(node: Node) -> bool:
    assignment = node.parent
    if (
        node.type != "identifier"
        or not assignment
        or assignment.type not in ("assignment", "assignment_expression")
        or assignment.child_by_field_name("left") != node
    ):
        return False
    statement = assignment.parent
    return bool(statement and statement.type == "expression_statement")


@dataclass(frozen=True, slots=True)
class Routine:
    role_calls: frozenset[tuple[bytes, int]]
    action_uses: frozenset[_ActionUse]


def _role_evidence(path: str, source: bytes, digest: _Digest) -> tuple[Routine, ...]:
    """Keep only the calls and writes near a role call in the same routine."""
    if not _ROLE_CALL.search(source):
        return ()
    roles: dict[int, set[tuple[bytes, int]]] = defaultdict(set)
    uses: dict[int, set[_ActionUse]] = defaultdict(set)
    for node in _nodes(path, source, _CALL_OR_WRITE):
        call = _invocation(node)
        if not call and not _local_write(node):
            continue
        routine = _routine(node)
        if routine is None:
            continue
        owner = routine.start_byte
        section = node.start_point.row // passages.SECTION_LINES
        name = source[node.start_byte : node.end_byte].decode()
        if call:
            if name.lower().endswith("tor") and (parts := _parts(name)):
                roles[owner].add((digest(parts[-1]), section))
                continue
            uses[owner].update((digest(word), section, "call") for word in _parts(name))
            if arguments := call.child_by_field_name("arguments"):
                for arg in arguments.named_children:
                    if arg.type == "identifier":
                        block = arg.start_point.row // passages.SECTION_LINES
                        text = source[arg.start_byte : arg.end_byte].decode()
                        uses[owner].update((digest(word), block, "input") for word in _parts(text))
        else:
            uses[owner].update((digest(word), section, "write") for word in _parts(name))
    routines = []
    for owner, calls in roles.items():
        nearby = {i for _, s in calls for i in (s - 1, s, s + 1)}
        actions = frozenset(use for use in uses[owner] if use[1] in nearby)
        routines.append(Routine(frozenset(calls), actions))
    return tuple(routines)


@dataclass(frozen=True, slots=True, repr=False)
class Document:
    path: str
    layout: passages.Layout
    positions: Mapping[bytes, tuple[int, ...]]
    content_digest: bytes
    active: bytes  # per section, 0 for none, 1 for control, 2 for return or yield
    type_only: bool = False
    routines: tuple[Routine, ...] = ()
    header: bytes = b""
    accesses: frozenset[bytes] = frozenset()
    returned: frozenset[tuple[int, bytes]] = frozenset()
    compared: frozenset[tuple[int, bytes]] = frozenset()


def _accesses(
    text: str, mask: bytearray, header: bytearray | None, digest: _Digest
) -> frozenset[bytes]:
    # Index exact member accesses separately. Adding them to the word
    # positions would lengthen the passage and change unrelated scores.
    names = set()
    for hit in _QUALIFIED_NAME.finditer(text):
        if mask[hit.start()] != 1 or (header and header[hit.start()]):
            continue
        names.add(hit[0].lower().replace("::", "."))
    return frozenset(digest(name) for name in names)


def build(
    catalog: FileCatalog,
    verified: Mapping[str, str],
    digest: _Digest,
    *,
    trees: dict[str, ast.Module] | None = None,
) -> tuple[tuple[Document, ...], connections.Links]:
    masks: dict[str, bytearray] = {}
    headers: dict[str, bytearray] = {}
    links = connections.build(
        catalog,
        verified,
        digest,
        terms=lambda text: terms(text, digest),
        masks=masks,
        headers=headers,
    )
    if len(masks) < 2 or any(passages._eligible(path) and path not in masks for path in verified):
        return (), MappingProxyType({})
    # Declaration checks can parse only a limited amount beyond the return
    # analysis. Share linked return trees when the extra budget could run out.
    shared: set[str] = set()
    if trees is not None and links:
        linked = {
            path
            for pair, group in links.items()
            if any(edge.kind in ("state", "typed", "construct") for edge in group)
            for path in pair
            if path not in trees
        }
        if sum(m.size_bytes or 0 for m in catalog._modules if m.path in linked) > EXTRA_PARSE_BYTES:
            shared = linked
    docs = _build(verified, masks, headers, digest, trees, shared)
    return docs, links if docs else MappingProxyType({})


def _control(line: str, match: re.Match[str], reserved: frozenset[str]) -> bool:
    word = match[0]
    if word not in reserved:
        return False
    if reserved is _PYTHON or reserved is _GO:
        return True
    if reserved is _JAVA:
        # A dollar sign is part of a Java identifier.
        return not (line[: match.start()].endswith("$") or line.startswith("$", match.end()))
    before = line[: match.start()].rstrip()
    after = line[match.end() : _MAX_LINE].lstrip()
    if reserved is _RUST:
        # A raw identifier or the operand of a macro can spell a keyword.
        return not before.endswith(("#", "(", "[", "!{")) and bool(after) and after[0] not in ")]}"
    # In scripts a bare keyword can be a property name. Look for the
    # operand of a jump on this line. A missing operand or an intervening
    # comment leaves the role of the token open.
    if before and not before.endswith(("{", "}", ";")):
        return False
    if word in {"return", "throw"}:
        return bool(after and after[0].isidentifier())
    return word in {"try", "else"} and after.startswith("{")


def _local_type_export(item: Node) -> bool:
    # A module specifier can survive as an empty import or re-export
    # under verbatimModuleSyntax. Only local exports are inert here.
    if item.type != "export_statement" or item.child_by_field_name("source"):
        return False
    clause = next((n for n in item.named_children if n.type == "export_clause"), None)
    return clause is not None and all(
        n.type == "export_specifier" and any(c.type == "type" for c in n.children)
        for n in clause.named_children
        if not n.is_extra
    )


def _type_only(parser: Parser, source: bytes) -> bool:
    """A function type can look like a callback implementation in the lexical index."""
    try:
        root = parser.parse(source).root_node
    except (ValueError, OverflowError):
        return False
    if root.has_error or root.descendant_count > _MAX_NODES:
        return False
    for item in root.named_children:
        if item.is_extra or item.type == "empty_statement":
            continue
        if item.type in ("import_statement", "export_statement"):
            if any(child.type == "type" for child in item.children) or _local_type_export(item):
                continue
            item = item.child_by_field_name("declaration") or item
        if item.type not in (
            "type_alias_declaration",
            "interface_declaration",
            "ambient_declaration",
        ):
            return False
    return True


def _layout(
    path: str, ends: list[int], code: bytearray, control: int, digest: _Digest
) -> passages.Layout:
    if not ends or ends[-1] != len(code):
        ends.append(len(code))
    title = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return passages.Layout(
        tuple(ends), bytes(code), frozenset(terms(title, digest)), 90, 0.35 + 0.65 * control / 3
    )


def _value_words(name: str) -> tuple[str, ...]:
    # Ranking drops words such as "type" and "code". They distinguish fields.
    return tuple(word.lower() for word in _PART.findall(name)) if name.isascii() else ()


def _operand_words(name: str) -> tuple[str, ...]:
    if name.startswith(("self.", "this.")):
        name = name.partition(".")[2]
    return _value_words(name)


def _result_nodes(module: ast.Module, source: str) -> Iterator[ast.AST]:
    # Only yield can occur inside an expression. In ordinary modules walk
    # the statement lists, skipping arguments, annotations and expressions.
    if "yield" in source:
        yield from ast.walk(module)
        return
    stack: list[ast.AST] = list(module.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Return):
            yield node
        else:
            stack.extend(getattr(node, "body", ()))
            stack.extend(getattr(node, "orelse", ()))
            if isinstance(node, (ast.Try, ast.TryStar)):
                stack.extend(node.handlers)
                stack.extend(node.finalbody)
            elif isinstance(node, ast.Match):
                stack.extend(node.cases)


def _python_results(
    path: str, sources: Mapping[str, str], trees: dict[str, ast.Module], *, share: bool = False
) -> dict[int, tuple[int, str | None]]:
    """Verify a direct field or one unambiguous alias before checking its spelling."""
    if not path.endswith(".py"):
        return {}
    source = sources[path]
    if not _RETURN_LINE.search(source):
        return {}
    has_field = "." in source and _RESULT_FIELD.search(source) is not None
    if not has_field and not share:
        return {}
    try:
        module = source_tree(path, sources, trees)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return {}
    if not has_field:
        return {}
    # A yield can be inside a larger expression. A physical newline may
    # separate the first member from the rest of a calculation.
    found: dict[int, tuple[int, str | None]] = {
        node.lineno - 1: (node.lineno - 1, None)
        for node in _result_nodes(module, source)
        if isinstance(node, (ast.Return, ast.Yield))
        and node.end_lineno == node.lineno
        and isinstance(node.value, ast.Attribute)
    }
    items = list(module.body)
    for item in module.body:
        if isinstance(item, ast.ClassDef):
            items.extend(item.body)
    for fn in items:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        assigned = {}
        counts = None
        for step in fn.body:
            if step.lineno != step.end_lineno:
                continue
            match step:
                case ast.Assign(
                    [ast.Name(name)], ast.Attribute(ast.Name(owner), field)
                ) | ast.AnnAssign(ast.Name(name), _, ast.Attribute(ast.Name(owner), field)):
                    assigned[name] = step.lineno - 1, f"{owner}.{field}"
                case ast.Return(ast.Name(name)) | ast.Expr(ast.Yield(ast.Name(name))) if (
                    name in assigned
                ):
                    if counts is None:
                        counts = _bindings(fn, namespace_only=True)
                        # A nested nonlocal write belongs to this scope even
                        # though the nested function's own locals do not.
                        for decl in ast.walk(fn):
                            if isinstance(decl, (ast.Nonlocal, ast.Global)):
                                counts.update(decl.names)
                    if counts[name] == 1:
                        found[step.lineno - 1] = assigned[name]
    return found


def _returned(
    lines: list[str],
    line: int,
    offset: int,
    mask: bytearray,
    digest: _Digest,
    path: str,
    results: dict[int, tuple[int, str | None]],
) -> Iterator[tuple[int, bytes]]:
    """Index the windows that return a named value, including a simple local alias."""
    text = lines[line]
    prefix = _RETURN.match(text)
    if (
        not prefix
        or mask[offset + len(prefix[1])] != 1
        or not (value := _VALUE.match(text, prefix.end()))
    ):
        return
    section = line // passages.SECTION_LINES
    first = section
    name = value[1]
    if path.endswith(".py"):
        if line not in results:
            return
        start_line, alias = results[line]
        first = start_line // passages.SECTION_LINES
        name = alias or name
    else:
        # A newline in a script can continue a member access or calculation.
        if value[3] or not (
            value[2]
            or path.endswith(".go")
            or (line + 1 < len(lines) and lines[line + 1].lstrip().startswith("}"))
        ):
            return
    if "." not in name:
        return
    parts = _operand_words(name)
    if len(parts) >= 2:
        key = digest(" ".join(parts))
        for start in range(max(0, section - 1), first + 1):
            yield start, key


def _comparisons(
    line: str, n: int, offset: int, mask: bytearray, digest: _Digest
) -> Iterator[tuple[int, bytes]]:
    # The subject can name the bound before or after the measured value.
    # A comparison inside a call or the inline body does not guard the branch.
    condition = _CONDITION.match(line)
    if not condition:
        return
    section = (n - 1) // passages.SECTION_LINES
    for hit in _COMPARISON.finditer(line, 0, condition.end()):
        if mask[offset + hit.start(1)] != 1 or mask[offset + hit.start(2)] != 1:
            continue
        left, right = _operand_words(hit[1]), _operand_words(hit[2])
        if not left or not right:
            continue
        for words in (left + right, right + left):
            key = digest(" ".join(words))
            for start in range(max(0, section - 1), section + 1):
                yield start, key


def _line_activity(
    line: str, mask: bytearray, start: int, reserved: frozenset[str]
) -> tuple[int, int]:
    """Count a control line once and mark whether it can return a value."""
    control = activity = 0
    for match in _CONTROL.finditer(line, 0, _MAX_LINE):
        if mask[start + match.start()] != 1:
            continue
        control = 1
        if _control(line, match, reserved):
            activity = 1
            if match[0] in {"yield", "return"} and _RESULT.match(line, match.end()):
                return control, _TRANSFER
    return control, activity


def _build(
    verified: Mapping[str, str],
    masks: dict[str, bytearray],
    headers: dict[str, bytearray],
    digest: _Digest,
    trees: dict[str, ast.Module] | None,
    shared: set[str],
) -> tuple[Document, ...]:
    """Discard the temporary lexicon when source indexing finishes."""
    remaining = _MAX_TOKENS
    memo: dict[str, _Spelling] = {}
    lexicon: dict[str, bytes] = {}
    docs = []
    parser = _parser(".ts") if any(p.endswith(_TYPESCRIPT) for p in masks) else None
    for path, text in verified.items():
        if path not in masks:
            continue
        positions: dict[bytes, list[int]] = defaultdict(list)
        ends = []
        code = bytearray()
        control = 0
        reserved = _ACTIVE.get(path[path.rfind(".") :], _BRACES)
        active = bytearray()
        mask = masks[path]
        declarations = headers.get(path)
        header = bytearray()
        start = 0
        returned: set[tuple[int, bytes]] = set()
        compared: set[tuple[int, bytes]] = set()
        results = (
            _python_results(path, verified, trees, share=path in shared)
            if trees is not None
            else {}
        )
        lines = text.split("\n")
        for n, line in enumerate(lines, 1):
            if (n - 1) % passages.SECTION_LINES == 0:
                active.append(0)
            if len(line) <= _MAX_LINE and ("return" in line or "yield" in line):
                returned.update(_returned(lines, n - 1, start, mask, digest, path, results))
            if len(line) <= _MAX_LINE and ("<" in line or ">" in line):
                compared.update(_comparisons(line, n, start, mask, digest))
            if active[-1] < _TRANSFER or control < 3:
                seen, level = _line_activity(line, mask, start, reserved)
                if seen:
                    control = min(3, control + seen)
                    active[-1] = max(active[-1], level)
            for term, i in _tokens(line, memo):
                if remaining <= 0:
                    return ()
                if term not in lexicon:
                    if len(lexicon) >= _MAX_FEATURES:
                        return ()
                    lexicon[term] = digest(term)
                positions[lexicon[term]].append(len(code))
                code.append(mask[start + i])
                if declarations:
                    header.append(declarations[start + i])
                remaining -= 1
            start += len(line) + 1
            if n % passages.SECTION_LINES == 0:
                ends.append(len(code))
        layout = _layout(path, ends, code, control, digest)
        postings = MappingProxyType({k: tuple(v) for k, v in positions.items()})
        source = text.encode()
        type_only = (
            parser is not None
            and path.endswith(_TYPESCRIPT)
            and not any(active)
            and any(word in text for word in ("type", "interface", "declare"))
            and _type_only(parser, source)
        )
        docs.append(
            Document(
                path,
                layout,
                postings,
                sha256(source).digest(),
                bytes(active),
                type_only,
                _role_evidence(path, source, digest),
                bytes(header),
                _accesses(text, mask, declarations, digest),
                frozenset(returned),
                frozenset(compared),
            )
        )
    return tuple(docs)


def ranked(
    docs: tuple[Document, ...],
    clauses: tuple[str, ...],
    digest: _Digest,
    *,
    code_only: bool = False,
) -> list[passages.Match]:
    weights = {
        digest(term): _MODIFIER.get(term[0], 1.0)
        for part in clauses
        for term, _ in _tokens(part, {})
    }
    return passages.rank(docs, weights, code_only=code_only)


def _body_word(doc: Document, index: int) -> bool:
    return doc.layout.code[index] == 1 and not (doc.header and doc.header[index])


def body_mentions(doc: Document, words: set[bytes]) -> bool:
    return any(_body_word(doc, i) for word in words for i in doc.positions.get(word, ()))


def observed_names(docs: tuple[Document, ...], context: str, digest: _Digest) -> bool:
    """An identifier in a symptom must appear in the code the reader will inspect."""
    for name in _ordered_anchors(context):
        if "." in name:
            key = digest(name.lower())
            if not any(key in doc.accesses for doc in docs):
                return False
        elif not any(body_mentions(doc, {digest("@" + name.lower())}) for doc in docs):
            return False
    return True


def in_body(doc: Document, hit: passages.Match, words: set[bytes], *, active: bool) -> bool:
    """A Python signature can match both questions even when the body is a stub."""
    terms = words & hit.code_terms
    if not terms:
        return False
    ends = doc.layout.ends
    for start in hit.supported:
        if active and not any(doc.active[start : start + 2]):
            continue
        if not doc.header:
            return True
        lo = ends[start - 1] if start else 0
        hi = ends[min(start + 1, len(ends) - 1)]
        for word in terms:
            indexes = doc.positions.get(word, ())
            for pos in range(bisect_left(indexes, lo), bisect_left(indexes, hi)):
                i = indexes[pos]
                if _body_word(doc, i):
                    return True
    return False


def _result_verb(part: str) -> re.Match[str] | None:
    # In "where is the yield limit used", yield names the limit.
    copula = re.match(r"where\s+(?:is|are|was|were)\b", part, re.I)
    for word in re.finditer(r"\b(?:returns?|returning|yields?|yielding)\b", part, re.I):
        if not word[0].lower().endswith("ing") and (
            copula or re.search(r"\b(?:the|a|an|my|our|their)\s+$", part[: word.start()], re.I)
        ):
            continue
        return word
    return None


def _location_evidence(doc: Document, part: str, hit: passages.Match, digest: _Digest) -> bool:
    # A reference can establish use. Applying a bound or returning a
    # value requires a comparison or result with the requested operands.
    passive = re.search(r"\s(applied|returned|yielded)$", part, re.I)
    active = _result_verb(part)
    if active and passive:
        return False
    subject = part[: passive.start()] if passive else part
    required = terms(subject, digest)
    if active:
        subject = part[active.end() :]
        required = terms(part[: active.start()], digest) | terms(subject, digest)
    if not required or not required <= hit.code_terms:
        return False
    if (passive or active) and len(terms(subject, digest)) < 2:
        return False
    result = None
    checks = doc.compared if passive and passive[1].lower() == "applied" else doc.returned
    if active or passive:
        name = re.sub(
            r"^(?:where\s+(?:is|are|was|were)\s+)?(?:(?:the|a|an|my|our|their)\s+)?",
            "",
            subject.strip(),
            flags=re.I,
        )
        result = digest(" ".join(_value_words(name)))
    ends = doc.layout.ends
    for start in hit.supported:
        if result and (start, result) not in checks:
            continue
        lo = ends[start - 1] if start else 0
        hi = ends[min(start + 1, len(ends) - 1)]
        if all(
            any(
                _body_word(doc, i)
                for i in indexes[bisect_left(indexes, lo) : bisect_left(indexes, hi)]
            )
            for indexes in (doc.positions[word] for word in required)
        ):
            return True
    return False


def agreed_owner(
    docs: tuple[Document, ...],
    parts: tuple[str, str, str],
    digest: _Digest,
    *,
    confirm_locations: bool = False,
) -> str:
    """A single answer needs independent code evidence for both operations."""
    context, left, right = parts
    observed = terms(context, digest)
    whole = ranked(docs, parts, digest)
    if len(whole) < 2 or whole[0].score <= whole[1].score or whole[0].local < 2:
        return ""
    code = ranked(docs, parts, digest, code_only=True)
    if (
        len(code) < 2
        or code[0].path != whole[0].path
        or code[0].local < 3
        or code[0].score <= 1.2 * code[1].score
    ):
        return ""
    owner = code[0].path
    doc = next(d for d in docs if d.path == owner)
    if doc.type_only or not observed_names((doc,), context, digest):
        return ""
    # Common words can make a large utility file lead both questions.
    # Each action must contribute its own code term to a winning window.
    support = whole[0].code_terms | code[0].code_terms
    decisive = False
    for part, other in ((left, right), (right, left)):
        candidates = ranked(docs, (part,), digest, code_only=True)
        if not candidates:
            return ""
        first, second = candidates[:2]
        shared = terms(other, digest) | observed
        action = passages.action_text(part)
        distinct = terms(action, digest) - shared
        # A condition can connect an action to the report, but cannot
        # replace evidence for the action in the winning window.
        context_words = distinct if action == part else terms(part, digest) - shared
        if (
            first.path != owner
            or first.score <= second.score
            or (confirm_locations and not _location_evidence(doc, part, first, digest))
            or not in_body(doc, first, context_words & support, active=True)
            or (action != part and not in_body(doc, first, distinct, active=True))
        ):
            return ""
        if first.score > 1.5 * second.score:
            decisive = True
    return owner if decisive else ""


def _nearby(
    full: passages.Match,
    action: passages.Match,
    observation: passages.Match,
    scales: tuple[float, float, float],
    active: bytes = b"",
) -> tuple[float, int]:
    """Require the observation and the action in the same pair of sections."""

    def relative(hit: passages.Match, k: int, scale: float) -> float:
        return min(1.0, hit.windows.get(k, 0.0) / scale)

    x, y, z = scales
    return max(
        (
            (relative(full, k, x) * relative(action, k, y) * relative(observation, k, z), k)
            for k in full.windows
            if not active or any(active[k : k + 2])
        ),
        default=(0.0, -1),
    )


def _covers_both(actions: tuple[str, str], evidence: set[bytes], digest: _Digest) -> bool:
    left, right = (terms(part, digest) for part in actions)
    return bool(evidence & (left - right) and evidence & (right - left))


def action_in_code(
    docs: tuple[Document, ...], path: str, context: str, question: str, digest: _Digest
) -> bool:
    """A report can repeat the symptom or subject in an unrelated log message."""
    actions = coordinated_actions(question)
    actor = passages.actor_prefix(question)
    if not actor and not actions:
        return True
    doc = next((d for d in docs if d.path == path), None)
    if not doc:
        return not actions
    words = terms(question, digest) - terms(actor, digest)
    evidence = {w for w in words if any(doc.layout.code[i] == 1 for i in doc.positions.get(w, ()))}
    if actions:
        return _covers_both(actions, evidence, digest)
    # A repeated verb can still identify the operation. For a filtered
    # verb such as "return", require two words of the repeated expression.
    verb = question.partition(actor)[2].strip().partition(" ")[0]
    decisive = (words - terms(context, digest)) | (terms(verb, digest) & words)
    return bool(evidence & decisive) if decisive else len(evidence) >= 2


def colocated(docs: tuple[Document, ...], context: str, question: str, digest: _Digest) -> str:
    """A single location needs independent agreement within a passage and across files."""
    if len(docs) < 2:
        return ""
    whole = ranked(docs, (context, question), digest)
    # A log can quote the entire operation performed by another file.
    asked = ranked(docs, (question,), digest, code_only=True)
    seen = ranked(docs, (context,), digest)
    if not whole or not asked or not seen or min(asked[0].score, seen[0].score) <= 0:
        return ""
    best = whole[0]
    if best.score < 2.5 or best.local < 2:
        return ""
    actions = {m.path: m for m in asked}
    observations = {m.path: m for m in seen}
    target = actions[best.path]
    symptom = observations[best.path]
    if (
        not target.local
        or not symptom.local
        or target.score * 2 < asked[0].score
        or symptom.score < 0.95 * seen[0].score
    ):
        return ""
    scales = (best.score, asked[0].score, seen[0].score)
    doc = next(d for d in docs if d.path == best.path)
    # The winning window needs a control statement of its own.
    # All windows of other files still compete, including declarations.
    score, section = _nearby(best, target, symptom, scales, doc.active)
    if score < 0.25:
        return ""
    for rival in whole[1:]:
        other = actions[rival.path]
        close = rival.score * 1.2 >= best.score and other.score * 2 >= target.score
        # A close alternative needs twice the separation within a
        # passage. A tied overall score never has a unique winner.
        rival_score, _ = _nearby(rival, other, observations[rival.path], scales)
        if rival.score >= best.score or rival_score * (2.0 if close else 1.5) >= score:
            return ""
    # Text common to both clauses can get two votes for a single fact.
    ends = doc.layout.ends
    lo = ends[section - 1] if section else 0
    hi = ends[min(section + 1, len(ends) - 1)]

    def local(words: set[bytes]) -> set[bytes]:
        return {
            w
            for w in words
            if any(lo <= i < hi and doc.layout.code[i] == 1 for i in doc.positions.get(w, ()))
        }

    left, right = terms(context, digest), terms(question, digest)
    visible = local(left | right)
    observation_words = visible & left
    action_words = visible - left
    if (steps := coordinated_actions(question)) and not _covers_both(steps, visible, digest):
        return ""
    # The actor and one input attribute can identify a logger. A
    # single other term needs to be the action, or an operand used
    # repeatedly in code that produces a value.
    subjects = {word for name in passages.actors(question) for word in terms(name, digest)}
    evidence = action_words - subjects
    if (
        not observation_words
        or not evidence
        or (observation_words <= right and len(action_words) < 2)
    ):
        return ""
    if subjects and len(evidence) == 1:
        actor = passages.actor_prefix(question)
        verb = question.partition(actor)[2].strip().partition(" ")[0] if actor else ""
        if not evidence & terms(verb, digest):
            positions = doc.positions[next(iter(evidence))]
            if (
                " and " in question.lower()
                or _TRANSFER not in doc.active[section : section + 2]
                or sum(lo <= i < hi and doc.layout.code[i] == 1 for i in positions) < 2
            ):
                return ""
    return best.path
