"""Match package defaults to a guarded Go read with an explicit alternative."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom import file_passage_terms as terms
from loom.file_options import (
    _PLATFORM,
    _body,
    _child,
    _conditional_import,
    _imports,
    _items,
    _nodes,
    _rebound,
    _stays_live,
    _text,
    go_loader,
    go_variants,
)
from loom.file_selection import _locations

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog


_Digest = Callable[[str], bytes]
_DEFAULT = re.compile(
    r"var[ \t]+([A-Z][a-zA-Z0-9_]{2,63})[ \t]*=[ \t]*[1-9]\d{0,5}"
    r"([ \t]*\*[ \t]*time\.(?:Nanosecond|Microsecond|Millisecond|Second|Minute|Hour))?"
)
# A package declaration precedes every candidate. The literal prefix
# lets the scanner skip directly to lines starting with a declaration.
_CANDIDATE = re.compile("\n" + _DEFAULT.pattern + r"[ \t\r]*$", re.M)
_ZERO = re.compile(
    r"^If (?:(?:I|we) (?:set|change) (?:it|the (?:value|setting)) to |"
    r"(?:it|the (?:value|setting)) is )(?:zero|0), ",
    re.I,
)


class Setting(NamedTuple):
    paths: tuple[str, str]
    platform: bytes
    name: frozenset[bytes]
    words: frozenset[bytes]
    effect: frozenset[bytes]
    duration: bool


def _targets(text: str) -> set[str]:
    return {p for p in re.findall(r"\b\w+\b", text.lower()) if p in _PLATFORM}


def _platform(path: str, source: str) -> str | None:
    # A build constraint can establish a match only if the report
    # names that target. Decline compound and custom constraints.
    leaf = path.rpartition("/")[2]
    if leaf.startswith((".", "_")):
        return None
    suffixes = leaf.partition(".")[0].split("_")[1:]
    names = set()
    if suffixes and suffixes[-1] in _PLATFORM:
        names.update(set(suffixes[-2:]) & _PLATFORM)
    seen = set()
    for tag in re.finditer(r"//[^\S\n]*(go:build|\+build)\b([^\n]*)", source):
        if (
            tag[1] in seen
            or tag.start() > source.find("package ")
            or (tag[1] == "go:build" and not tag[0].startswith("//go:build"))
            or tag[2].strip() not in _PLATFORM
        ):
            return None
        seen.add(tag[1])
        names.add(tag[2].strip())
    return next(iter(names), "") if len(names) <= 1 else None


def _comment(node: Node, name: str) -> str:
    rows: list[str] = []
    line = node.start_point.row
    while comment := node.prev_sibling:
        if comment.type != "comment" or comment.end_point.row != line - 1:
            break
        if (
            not _text(comment).startswith("//")
            or (comment.prev_sibling and comment.prev_sibling.end_point.row == line - 1)
            or len(rows) >= 8
            or comment.end_byte - comment.start_byte > 256
        ):
            return ""
        rows.append(_text(comment)[2:].strip())
        line = comment.start_point.row
        node = comment
    return " ".join(reversed(rows)) if rows and rows[-1].startswith(name + " ") else ""


def _direct_call(call: Node) -> bool:
    if call.type != "call_expression":
        return False
    target = call.child_by_field_name("function")
    if not target:
        return False
    if target.type == "identifier":
        return _text(target) != "panic"
    receiver = target.child_by_field_name("operand")
    if target.type != "selector_expression" or not receiver or receiver.type != "identifier":
        return False
    # A package alias can change the qualifier of a terminating call.
    return _child(target, "field") not in (
        "Exit",
        "Goexit",
        "Fatal",
        "Fatalf",
        "Fatalln",
        "Panic",
        "Panicf",
        "Panicln",
    )


def _arguments(statement: Node) -> list[Node] | None:
    if statement.type != "expression_statement" or not _stays_live([statement]):
        return None
    children = _items(statement)
    if len(children) != 1 or not _direct_call(children[0]):
        return None
    args = children[0].child_by_field_name("arguments")
    if not args or any(_nodes(args, "call_expression", "func_literal")):
        return None
    return _items(args)


def _first_check(body: list[Node]) -> Node | None:
    branch = next((s for s in body if _arguments(s) is None), None)
    if not branch or branch.type != "if_statement" or branch.child_by_field_name("initializer"):
        return None
    return branch


def _conditions(fn: Node) -> Iterator[tuple[Node, str]]:
    # Permit one enclosing predicate call. A nonempty string test
    # before the call also needs its own verified package default.
    outer = _first_check(_body(fn))
    if not outer:
        return
    yield outer, ""
    test = outer.child_by_field_name("condition")
    guard = ""
    if test and test.type == "binary_expression" and _child(test, "operator") == "&&":
        check = test.child_by_field_name("left")
        if (
            not check
            or check.type != "binary_expression"
            or _child(check, "operator") != "!="
            or _child(check, "right") != '""'
            or not (guard := _child(check, "left")).isidentifier()
        ):
            return
        test = test.child_by_field_name("right")
    if not test or not _direct_call(test) or _items(test.child_by_field_name("arguments")):
        return
    if nested := _first_check(_body(outer, "consequence")):
        yield nested, guard


def _alternative(branch: Node, name: str) -> str:
    test = branch.child_by_field_name("condition")
    if (
        not test
        or test.type != "binary_expression"
        or _child(test, "left") != name
        or _child(test, "right") != "0"
        or _child(test, "operator") not in (">", "!=", "==")
    ):
        return ""
    positive, zero = _body(branch, "consequence"), _body(branch, "alternative")
    if _child(test, "operator") == "==":
        positive, zero = zero, positive
    if (
        not zero
        or len(positive) != 1
        or not any(_text(i) == name for i in _arguments(positive[0]) or ())
    ):
        return ""
    # The message must be reached on entry to the zero branch.
    return " ".join(
        _text(i)
        for i in _arguments(zero[0]) or ()
        if i.type in ("interpreted_string_literal", "raw_string_literal")
    )


def _bindings(root: Node, name: str, expected: int) -> bool:
    # The term index folds case and inflections. Check the spelling
    # in the two syntax trees before accepting a package binding.
    count = 0
    for node in _nodes(root, "import_spec", "identifier", "package_identifier", "type_identifier"):
        if node.type == "import_spec":
            if _conditional_import(node) or _text(node).startswith("."):
                return False
        elif _text(node) == name:
            count += 1
    return count == expected


def _nonempty_string(root: Node, name: str) -> bool:
    if not _bindings(root, name, 1):
        return False
    for declaration in _items(root):
        if declaration.type != "var_declaration":
            continue
        for spec in _items(declaration):
            if spec.type != "var_spec" or _child(spec, "name") != name:
                continue
            values = _items(spec.child_by_field_name("value"))
            return (
                len(spec.children_by_field_name("name")) == len(values) == 1
                and values[0].type in ("interpreted_string_literal", "raw_string_literal")
                and bool(_text(values[0])[1:-1].replace("\r", ""))
            )
    return False


def _site(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    docs: tuple[terms.Document, ...],
    owner: str,
    reader: str,
    name: str,
    digest: _Digest,
) -> Setting | None:
    pair = {path: sources[path] for path in (owner, reader)}
    variants = go_variants(pair)
    platform = _platform(reader, pair[reader])
    if (
        owner in variants
        or any(p.endswith("_test.go") for p in pair)
        or platform is None
        or (reader in variants and not platform)
    ):
        return None
    variables: list[Node] = []
    try:
        decls = go_loader(
            catalog,
            pair,
            variants=variants - {reader},
            visit_declaration=lambda node: (
                variables.append(node) if node.type == "var_declaration" else None
            ),
        )()
    except (ValueError, OverflowError):
        return None
    for node in variables:
        if (match := _DEFAULT.fullmatch(_text(node))) and match[1] == name:
            break
    else:
        return None
    comment = _comment(node, name)
    if not comment or not node.parent or (match[2] and '"time"' not in _imports(node.parent)):
        return None
    targets = _targets(comment)
    if platform:
        targets.add(platform)
    if len(targets) > 1:
        return None
    for fn in decls.values():
        if fn.row.path != reader or fn.row.kind != "function":
            continue
        for branch, guard in _conditions(fn.node):
            if not (effect := _alternative(branch, name)):
                continue
            if not fn.node.parent or _rebound(fn.node, name):
                return None
            if not _bindings(node.parent, name, 1) or not _bindings(fn.node.parent, name, 2):
                return None
            if guard and (
                not _nonempty_string(node.parent, guard)
                or _rebound(fn.node.parent, guard)
                or _reader(guard, owner, docs, digest, minimum=1) != reader
            ):
                return None
            return Setting(
                (owner, reader),
                digest(next(iter(targets))) if targets else b"",
                frozenset(terms.terms(name, digest)),
                frozenset(terms.terms(comment, digest)),
                frozenset(terms.terms(effect, digest)),
                bool(match[2]),
            )
    return None


def _reader(
    name: str, owner: str, docs: tuple[terms.Document, ...], digest: _Digest, *, minimum: int = 2
) -> str:
    # Each role must account for every occurrence of this spelling in
    # code. Another read or write, even in an unindexed function, defers.
    token = next(terms._tokens(name, {}), None)
    if not token:
        return ""
    key = digest(token[0])
    counts = {
        d.path: sum(d.layout.code[i] == 1 for i in d.positions[key])
        for d in docs
        if key in d.positions
    }
    if not counts.pop(owner, 0) or sum(n > 0 for n in counts.values()) != 1:
        return ""
    return next(
        (
            p
            for p, v in counts.items()
            if v >= minimum and p.rpartition("/")[0] == owner.rpartition("/")[0]
        ),
        "",
    )


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    docs: tuple[terms.Document, ...],
    digest: _Digest,
) -> tuple[Setting, ...]:
    if (
        not 2 <= len(sources) == len(docs) == len(catalog._modules) <= 64
        or catalog.path_prefix
        or catalog.extension not in ("", ".go")
        or catalog._links_omitted
        or sum(m.size_bytes or 0 for m in catalog._modules) > 512 * 1024
    ):
        return ()
    potential = [
        (path, m[1]) for path, source in sources.items() for m in _CANDIDATE.finditer(source)
    ]
    # Missing tokens in a long line could hide another writer.
    if not 1 <= len(potential) <= 64 or any(
        max(map(len, text.split("\n"))) > terms._MAX_LINE for text in sources.values()
    ):
        return ()
    result = []
    budget = 512 * 1024
    for path, name in potential:
        if reader := _reader(name, path, docs, digest):
            budget -= len(sources[path].encode()) + len(sources[reader].encode())
            if budget < 0:
                return ()
            if site := _site(catalog, sources, docs, path, reader, name, digest):
                result.append(site)
    return tuple(result)


def paths(
    query: str,
    parts: tuple[str, str, str],
    settings: tuple[Setting, ...],
    docs: tuple[terms.Document, ...],
    digest: _Digest,
) -> tuple[str, ...] | None:
    """Leave unrelated reports to ranking. A default and zero check need a verified pair."""
    context, first, second = parts
    if not re.search(r"\bdefault\b", first, re.I) or not (zero := _ZERO.match(second)):
        return None
    if not settings:
        return ()
    platforms = {digest(p) for p in _targets(query)}
    observed = {
        digest(p) for p in re.findall(r"(?<![-\w])\w+\b", context.lower()) if p in _PLATFORM
    }
    if platforms != observed or (
        platforms and re.search(r"\b(?:non|outside|off|besides)\b", context, re.I)
    ):
        return ()
    observe = terms.terms(context, digest)
    duration = re.match(r"how\s+long\s+", first, re.I)
    subject = first[duration.end() :] if duration else first
    left = terms.terms(subject, digest) - {digest("default")}
    right = terms.terms(second[zero.end() :], digest)
    if not left - observe - right:
        return ()
    timing = terms.terms("delay duration interval pause period sleep time timeout wait", digest)
    matches = []
    for setting in settings:
        if setting.platform and platforms != {setting.platform}:
            continue
        if not (observe - left - right) & setting.words:
            continue
        if duration and not setting.duration:
            continue
        # A documented duration can admit timing synonyms. The declaration
        # must still account for every word that identifies the operation.
        aliases = timing if duration and timing & setting.words else set()
        if not left & (setting.name | aliases) or left - setting.words - aliases:
            continue
        if (right - left - observe) & setting.effect & setting.words:
            matches.append(setting.paths)
    if len(matches) != 1:
        return ()
    selected = tuple(doc for doc in docs if doc.path in matches[0])
    if len(selected) != 2 or not terms.observed_names(selected, context, digest):
        return ()
    return _locations(query, matches[0])
