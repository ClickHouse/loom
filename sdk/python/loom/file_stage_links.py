"""Group Rust forwarders by their two implementation files."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_selection import _EXCLUSION, _locations, _ordered_anchors, _root
from loom.pointers import DOC_WORDS, TEST_WORDS

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration

_LIB = "src/lib.rs"
_BUDGET = 128 * 1024
_ROLE = r"(?:(?:the|an?) )?(?P<role>[a-z]{4,}er)"
_SUBJECT = r"(?:(?:an?|the|that|its) )?(?P<detail>[a-z]{4,})"
_DETAIL = rf"{_SUBJECT}(?: (?:number|value|field|flag))?"
_ACTION = r"(?:check|get|handle|hold|load|pass|read|record|represent|save|set|store|use|write)"
_NOUN = r"(?:check|handling|recording|representation|storage|use)"
_PASSIVE = (
    r"(?:checked|handled|held|loaded|passed|read|recorded|represented|saved|set|stored|used|written)"
    rf" (?:by|in) {_ROLE}"
)
_CLAUSES = (
    re.compile(
        rf"(?:how (?:does )?)?{_ROLE} "
        rf"(?:(?:choose|decide|determine)s? (?:how|when|whether) to )?{_ACTION}s? {_DETAIL}"
    ),
    re.compile(rf"(?:how )?{_DETAIL} is {_PASSIVE}"),
    re.compile(rf"how is {_DETAIL} {_PASSIVE}"),
    re.compile(
        rf"{_ROLE}'s (?:{_NOUN} of|(?:decision|choice) (?:to {_ACTION}|"
        rf"about (?:checking|handling|reading|recording|storing|using))) {_DETAIL}"
    ),
)
_FROM = re.compile(rf"(?:{_DETAIL} )?from ")
_REFERENCE = re.compile(rf"its (?P<noun>{_NOUN}) (?:in|by) {_ROLE}")
_THROUGH = re.compile(r" (?:to|through) ")
_JOIN = re.compile(r",? (?:and(?: then)?|then) |\? (?=how )")
_OTHER = re.compile(
    r"\b(?:not|no|never|or|unless|instead|except|only|defined?|declared?|examples?|"
    r"test\w*|document\w*|before|after|which|where|files?|paths?|fails?|errors?|crash(?:es)?)\b"
)
_COMPARISON = re.compile(
    r"why (?:does|do|can) (?:(?:an?|the) )?([a-z]+) (?:succeed|work) (?:on|for|with) "
    r"(?:both|all) (?:inputs|examples|cases|values)"
)
_NUMBER = r"[0-9]+(?:\.[0-9]+)*"
_OPERANDS = rf"(?:both )?(?P<left>{_NUMBER}) and (?P<right>{_NUMBER})"
_KIND = r"(?:condition|constraint|format|pattern|requirement|rule|template)"
_PATTERN = (
    rf"(?:the |an? )?{_KIND} "
    r"(?P<pattern>(?:[0-9]+|[a-z*])(?:\.(?:[0-9]+|[a-z*]))+)"
)
_INPUTS = re.compile(
    rf"(?:what (?:makes|lets)|why (?:can|do|would)) {_OPERANDS} "
    rf"(?P<verb>[a-z]+)(?: {_PATTERN})?"
)
_PATTERN_FIRST = re.compile(rf"why (?:does|can|would) {_PATTERN} (?P<verb>[a-z]+) {_OPERANDS}")
_OBSERVED = re.compile(
    rf"{_OPERANDS} (?:match|satisfy) (?:(?:my|our|the|an?) )?"
    rf"(?P<pattern>{_NUMBER}\.[x*])(?: {_KIND})?\. "
)
_REPRESENT = re.compile(rf"how does {_ROLE} (?:encode|represent|store|record) {_DETAIL}")
_DECIDE = re.compile(
    rf"what does {_ROLE} use to (?:decide|determine) whether to (?:compare|check) {_DETAIL}"
)
_DECISION = re.compile(
    rf"{_ROLE}'s (?:decision|choice) (?:to (?:compare|check)|about (?:comparing|checking)) "
    rf"{_SUBJECT}(?: (?:numbers?|values?|fields?|versions?))?"
)
_Key = tuple[str, str]
_Variant = tuple[bytes, bytes, bytes]


class _Request(NamedTuple):
    first: str
    second: str
    left: str
    right: str
    decision: bool = False


class Stage(NamedTuple):
    path: str
    words: frozenset[tuple[bytes, bytes]]
    stored: frozenset[_Variant]
    decisions: frozenset[tuple[_Variant, bytes]]


def _compares(text: str, roles: tuple[str, str]) -> bool:
    if example := _COMPARISON.fullmatch(text):
        return _root(example[1]) + "er" in roles
    inputs = _INPUTS.fullmatch(text) or _PATTERN_FIRST.fullmatch(text)
    return bool(inputs and _root(inputs["verb"]) + "er" in roles and _fits(inputs))


def _fits(inputs: re.Match[str]) -> bool:
    if inputs["left"] == inputs["right"]:
        return False
    if inputs["pattern"]:
        # Both values must fit the same pattern, including every literal part.
        pattern = inputs["pattern"].split(".")
        for value in (inputs["left"], inputs["right"]):
            parts = value.split(".")
            if len(parts) != len(pattern) or any(
                p.isdigit() and p != v for p, v in zip(pattern, parts, strict=True)
            ):
                return False
    return True


def _bind(text: str, subject: str | None = None) -> tuple[str, str] | None:
    if subject:
        # In "trace X from ...", the first operation must refer back to X.
        if ref := _REFERENCE.fullmatch(text):
            return ref["role"], _root(subject)
        if not text.endswith(" it"):
            return None
        text = text[:-2] + subject
    for clause in _CLAUSES:
        if match := clause.fullmatch(text):
            return match["role"], _root(match["detail"])
    return None


def _request(query: str) -> _Request | None:
    if len(query) > 256:
        return None
    query = query.replace("’", "'")
    if not query.isascii():
        return None
    lower = query.lower()
    text = " ".join(lower.split()).rstrip(".?")
    preface = ""
    observed = _OBSERVED.match(text)
    if observed:
        if not _fits(observed):
            return None
        text = text[observed.end() :]
    elif text.startswith(("why ", "what ")):
        preface, _, text = text.partition("? ")
    command = observed and re.match(r"(?:please )?explain why by (?:tracing|following) ", text)
    command = command or re.match(r"(?:please )?(?:trace|follow|explain) ", text)
    if not command and not text.startswith("how "):
        return None
    if command:
        text = text[command.end() :]
    start = _FROM.match(text) if command else None
    if observed and command and not (start and start["detail"]):
        return None
    if start:
        text = text[start.end() :]
    for split in (_THROUGH if start else _JOIN).finditer(text):
        left, right = text[: split.start()], text[split.end() :]
        if not observed:
            a = _bind(left, start["detail"] if start else None)
            b = _bind(right)
        else:
            origin = (_REFERENCE if start else _REPRESENT).fullmatch(left)
            decision = (_DECISION if start else _DECIDE).fullmatch(right)
            if not origin or not decision or decision["role"] != "matcher":
                continue
            if start and origin["noun"] not in ("representation", "storage", "recording"):
                continue
            a = origin["role"], _root(start["detail"] if start else origin["detail"])
            b = decision["role"], _root(decision["detail"])
        if not a or not b or a[0] == b[0] or a[1] == b[1]:
            continue
        if (
            _ordered_anchors(query)
            or _EXCLUSION.search(lower)
            or _OTHER.search(lower)
            or (DOC_WORDS | TEST_WORDS).intersection(re.findall("[a-z]+", lower))
            or (preface and not _compares(preface, (a[0], b[0])))
        ):
            return None
        return _Request(a[0], b[0], a[1], b[1], bool(observed))
    return None


def _parser() -> Parser | None:
    try:
        import tree_sitter_rust
        from tree_sitter import Language, Parser

        return Parser(Language(tree_sitter_rust.language()))
    except (ImportError, OSError, TypeError, ValueError):
        # A thin installation can still search the live index.
        return None


def rust_package(catalog: FileCatalog) -> bool:
    files = catalog._modules
    return (
        3 <= len(files) <= 32
        and any(m.path == _LIB for m in files)
        and all(m.path.endswith(".rs") for m in files)
        and sum(m.size_bytes or 0 for m in files) <= _BUDGET
    )


def _entries(catalog: FileCatalog) -> dict[_Key, _Declaration]:
    if not rust_package(catalog):
        return {}
    methods: dict[_Key, _Declaration] = {}
    conflicts = {name.lower() for name in catalog._owners}
    for rows in catalog._owners.values():
        for row in rows:
            if row.kind != "function" or not re.fullmatch(r"[a-z]{4,}", row.name):
                continue
            role = _root(row.name) + "er"
            if row.path != _LIB or not (
                m := re.fullmatch(r"crate::([A-Z]\w*)::\w+", row.qualified)
            ):
                conflicts.add(role)
                continue
            key = m[1], role
            if key in methods or len(methods) >= 32:
                return {}
            methods[key] = row
    counts = Counter(owner for owner, _ in methods)
    return {k: row for k, row in methods.items() if counts[k[0]] > 1 and k[1] not in conflicts}


def can_stage(catalog: FileCatalog, query: str, paths: tuple[str, ...]) -> bool:
    if not (request := _request(query)) or not _locations(query, paths[:2]):
        return False
    entries = _entries(catalog)
    return (
        any(role == request.first and (owner, request.second) in entries for owner, role in entries)
        and _parser() is not None
    )


def stage_paths(
    query: str, stages: Mapping[_Key, Stage | None], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not stages or not (request := _request(query)):
        return ()
    a, b = digest(request.left), digest(request.right)
    pairs = set()
    verified = not request.decision
    for (owner, role), left in stages.items():
        if role != request.first or (owner, request.second) not in stages:
            continue
        right = stages[owner, request.second]
        if not left or not right or left.path == right.path:
            return ()
        shared = left.words & right.words
        if not {a, b} <= {word for word, _ in shared}:
            return ()
        # Several owners can forward to the same files. One must supply
        # both the stored variant and the decision on that exact field.
        if not verified:
            enums = [enum for word, enum in shared if word == a]
            verified = len(enums) == 1 and any(
                variant[:2] == (a, enums[0]) and (variant, b) in right.decisions
                for variant in left.stored
            )
        pairs.add((left.path, right.path))
    return _locations(query, next(iter(pairs))) if verified and len(pairs) == 1 else ()


def _text(node: Node | None) -> str:
    return (node.text or b"").decode() if node else ""


class _Module(NamedTuple):
    path: str
    root: Node
    imports: dict[str, str]
    children: set[str]
    types: dict[str, set[str]]
    functions: dict[str, Node]
    structs: dict[str, Node]
    facts: dict[str, tuple[set[tuple[str, str]], set[str]]]


def _items(
    parent: Node, *, trusted: tuple[str, ...] = ("#[derive(", "#[non_exhaustive]")
) -> Iterator[Node]:
    """A conditional declaration or a redirected module cannot bind a call."""
    marked = False
    for item in parent.named_children:
        if item.is_extra:
            continue
        if item.type == "attribute_item":
            marked |= not _text(item).startswith(trusted)
            continue
        if not marked:
            yield item
        marked = False


def _conditional(root: Node) -> bool:
    # Inspect attribute tokens only. A comment or feature name can say cfg.
    pending = [n for n in root.named_children if n.type == "inner_attribute_item"]
    while pending:
        node = pending.pop()
        if node.type == "identifier" and _text(node).removeprefix("r#") == "cfg":
            return True
        if node.type in {"inner_attribute_item", "attribute", "token_tree"}:
            pending.extend(n for n in node.named_children if not n.is_extra)
    return False


def _available(root: Node) -> bool:
    return not root.has_error and root.descendant_count <= 20_000 and not _conditional(root)


def _module(path: str, root: Node, rows: Mapping[str, _Declaration]) -> _Module | None:
    if not _available(root):
        return None
    scope = "crate::" if path == _LIB else f"crate::{path[4:-3]}::"
    result = _Module(path, root, {}, set(), {}, {}, {}, {})
    for item in _items(root):
        if item.type == "use_declaration":
            use = re.fullmatch(r"(?:pub )?use ((?:\w+::)+)(\w+|\{\w+(?:, \w+)*\});", _text(item))
            if not use:
                return None
            for name in use[2].strip("{}").split(", "):
                if name in result.imports:
                    return None
                result.imports[name] = use[1]
        elif item.type == "mod_item":
            if mod := re.fullmatch(r"(?:pub )?mod (\w+);", _text(item)):
                if mod[1] in result.children:
                    return None
                result.children.add(mod[1])
        elif item.type in ("struct_item", "enum_item"):
            name = _text(item.child_by_field_name("name"))
            if _verified(item, rows.get(scope + name), path):
                result.types[name] = set()
                if item.type == "struct_item":
                    result.structs[name] = item
                if item.type == "enum_item" and (body := item.child_by_field_name("body")):
                    result.types[name].update(
                        _text(v.child_by_field_name("name"))
                        for v in _items(body)
                        if v.type == "enum_variant"
                    )
        elif item.type == "function_item":
            name = _text(item.child_by_field_name("name"))
            if _verified(item, rows.get(scope + name), path):
                result.functions[name] = item
        elif item.type == "impl_item":
            owner = _text(item.child_by_field_name("type"))
            body = item.child_by_field_name("body")
            if not body or not owner.isidentifier():
                continue
            for node in _items(body):
                if node.type != "function_item":
                    continue
                key = owner + "::" + _text(node.child_by_field_name("name"))
                if _verified(node, rows.get(scope + key), path):
                    result.functions[key] = node
    return result


def _verified(node: Node, row: _Declaration | None, path: str) -> bool:
    return bool(
        row
        and row.tier == "treesitter"
        and row.path == path
        and row.kind + "_item" == node.type
        and row.name == _text(node.child_by_field_name("name"))
        and row.start == node.start_point.row + 1
        and row.end == node.end_point.row + 1
    )


def _boolean(node: Node | None) -> bool | None:
    """A literal, possibly grouped or negated. Do not evaluate user expressions."""
    negate = False
    while node and node.type in (
        "parenthesized_expression",
        "unary_expression",
        "block",
        "const_block",
    ):
        if node.type == "unary_expression":
            if node.children[0].type != "!":
                return None
            negate = not negate
        parts = [n for n in node.named_children if not n.is_extra]
        if len(parts) != 1:
            return None
        node = parts[0]
    if node and node.type == "boolean_literal":
        return (_text(node) == "true") != negate
    return None


def _constant_branch(node: Node) -> bool:
    if node.type == "binary_expression":
        op = node.child_by_field_name("operator")
        if not op or op.type not in ("&&", "||"):
            return False
        left = _boolean(node.child_by_field_name("left"))
        return left is False if op.type == "&&" else left is True
    if node.type == "let_chain":
        return any(_boolean(part) is False for part in node.named_children)
    field = "value" if node.type == "match_expression" else "condition"
    return _boolean(node.child_by_field_name(field)) is not None


def _facts(node: Node) -> tuple[set[tuple[str, str]], set[str]]:
    """Only field uses, variants and direct local calls in this function count."""
    words: set[tuple[str, str]] = set()
    calls: dict[str, int] = {}
    bindings: dict[str, int] = {}
    stack = list(node.named_children)
    while stack:
        child = stack.pop()
        if child.type in ("function_item", "use_declaration", "attribute_item"):
            return set(), set()
        if child.type in ("const_item", "static_item"):
            # Item names shadow module functions even before their declaration.
            bindings[_text(child.child_by_field_name("name")).removeprefix("r#")] = 0
            continue
        if (
            child.type == "expression_statement"
            and child.named_children
            and child.named_children[0].type
            in ("return_expression", "continue_expression", "break_expression")
            and child.next_named_sibling
        ):
            return set(), set()
        if _constant_branch(child):
            return set(), set()
        if child.type in (
            "closure_expression",
            "macro_invocation",
            "token_tree",
        ) or child.type.endswith("_item"):
            continue
        if child.type in ("field_identifier", "shorthand_field_initializer"):
            parent = child.parent
            if parent and parent.parent and parent.parent.type != "call_expression":
                words.add((_text(child), ""))
        elif child.type == "scoped_identifier":
            name = _text(child.child_by_field_name("name"))
            scope = child.child_by_field_name("path")
            if name[:1].isupper() and scope and scope.type == "identifier":
                words.add((name, _text(scope)))
        elif child.type == "call_expression":
            callee = child.child_by_field_name("function")
            if callee and callee.type == "identifier":
                name = _text(callee)
                calls[name] = min(calls.get(name, child.start_byte), child.start_byte)
        if pattern := child.child_by_field_name("pattern"):
            # In `let value = value(input);` the new binding starts after the call.
            bound = child.end_byte if child.type == "let_declaration" else child.start_byte
            for word in re.findall(r"\w+", _text(pattern)):
                bindings[word] = min(bindings.get(word, bound), bound)
        stack.extend(child.named_children)
    return words, {name for name, pos in calls.items() if pos < bindings.get(name, node.end_byte)}


def _linked(
    owner: str,
    row: _Declaration,
    root: _Module,
    load: Callable[[str], _Module | None],
    catalog: FileCatalog,
    digest: Callable[[str], bytes],
) -> Stage | None:
    node = root.functions.get(owner + "::" + row.name)
    if not node or owner not in root.types:
        return None
    call = re.fullmatch(
        r"pub fn \w+\(([^()]+)\) -> [^{};]+ \{\s*(\w+)::(\w+)\(([\w, ]+)\)\s*\}",
        _text(node),
    )
    if not call:
        return None
    params, receiver, name, args = call.groups()
    actual = params.split(", ")
    names = ["self" if p == "&self" else p.partition(": ")[0] for p in actual]
    if names != args.split(", "):
        return None
    key = name
    if receiver == owner:
        key = owner + "::" + name
        candidates = catalog._owners.get(name, ())
        if len({d.path for d in candidates}) != 1:
            return None
        receiver = candidates[0].path[4:-3]
    mod = load(receiver) if receiver in root.children else None
    if not mod or mod.imports.get(owner) != "crate::":
        return None
    target = mod.functions.get(key)
    if not target:
        return None
    if key != name:
        parent = target.parent.parent if target.parent else None
        trait = _text(parent.child_by_field_name("trait")) if parent else ""
        # An inherent method on a type alias takes precedence over the trait.
        allowed = {
            f"crate::{receiver}::{ty}::{name}"
            for ty in root.types
            if mod.imports.get(ty) == "crate::"
        }
        if (
            not trait
            or not root.imports.get(trait)
            or root.imports[trait] != mod.imports.get(trait)
            or any(d.qualified not in allowed for d in catalog._owners[name])
        ):
            return None
    expected = ["&" + owner if p == "&self" else p.partition(": ")[2] for p in actual]
    formals = _text(target.child_by_field_name("parameters"))[1:-1].split(", ")
    if expected != [p.partition(": ")[2] for p in formals]:
        return None
    return _evidence(key, owner, mod, root, digest)


def _optional_fields(node: Node, left: str, right: str) -> set[str]:
    """A present field must control a rejection against its peer on the other input."""
    body = node.child_by_field_name("body")
    fields = set()
    if not body or _text(node.child_by_field_name("return_type")) != "bool":
        return set()
    for statement in _items(body):
        text = " ".join(_text(statement).split())
        if prior := re.fullmatch(r"if (\w+)\.(\w+) != (\w+)\.\2 \{ return false; \}", text):
            if {prior[1], prior[3]} != {left, right}:
                break
            continue
        check = re.fullmatch(
            r"if let Some\((\w+)\) = (\w+)\.(\w+) \{ if "
            r"(?:\1 != (\w+)\.\3|(\w+)\.\3 != \1) \{ return false; \} \}",
            text,
        )
        if not check or check[1] in ("_", left, right) or check[2] != left:
            break
        if (check[4] or check[5]) != right:
            break
        fields.add(check[3])
    return fields


def _steps(fn: Node) -> list[Node]:
    body = fn.child_by_field_name("body")
    return list(_items(body)) if body else []


def _variant(value: str, field: str, digest: Callable[[str], bytes]) -> _Variant:
    enum, word = value.split("::")
    # Bind the exact variant and field across files, even if two names stem alike.
    return digest(_root(word)), digest(enum), digest(field + ":" + word)


def _switch(
    mod: _Module, key: str, seen: set[str], owner: str
) -> tuple[str, Node, str, str] | None:
    """Find a switch at the entry or one direct call on the original operands."""
    params = _text(mod.functions[key].child_by_field_name("parameters"))
    # An associated function can take the parsed value second and
    # switch on a same-named field of the first argument.
    args = re.fullmatch(rf"\((\w+): &{re.escape(owner)}, (\w+): &\w+\)", params)
    if not args or args[1] == args[2]:
        return None
    left, right = args.groups()
    for _ in range(2):
        fn = mod.functions[key]
        steps = _steps(fn)
        if len(steps) != 1 or _text(fn.child_by_field_name("return_type")) != "bool":
            return None
        expr = steps[0]
        if expr.type == "expression_statement":
            branch = expr.named_children[0]
            return (key, branch, left, right) if branch.type == "match_expression" else None
        # The left operand must succeed before any other checks can run.
        if expr.type == "binary_expression" and _text(expr.child_by_field_name("operator")) == "&&":
            first = expr.child_by_field_name("left")
            if not first:
                return None
            expr = first
        call = re.fullmatch(rf"(\w+)\({left}, {right}\)", _text(expr))
        if not call or call[1] not in seen or call[1] not in mod.facts[key][1]:
            return None
        key = call[1]
        if params != _text(mod.functions[key].child_by_field_name("parameters")):
            return None
    return None


def _decisions(
    mod: _Module, key: str, seen: set[str], owner: str, digest: Callable[[str], bytes]
) -> frozenset[tuple[_Variant, bytes]]:
    """Bind a variant to the comparison helper in its own match arm."""
    if not (switch := _switch(mod, key, seen, owner)):
        return frozenset()
    name, branch, left, right = switch
    arms = branch.child_by_field_name("body")
    subject = re.fullmatch(rf"{left}\.(\w+)", _text(branch.child_by_field_name("value")))
    if not arms or not subject:
        return frozenset()
    params = _text(mod.functions[name].child_by_field_name("parameters"))
    taken: set[str] = set()
    found = set()
    remaining = 32
    checked: dict[str, set[str]] = {}
    for arm in _items(arms):
        pattern = _text(arm.child_by_field_name("pattern"))
        if not re.fullmatch(r"\w+::\w+(?: \| \w+::\w+)*", pattern):
            break
        variants = set(pattern.split(" | ")) - taken
        taken.update(variants)
        value = _text(arm.child_by_field_name("value"))
        call = re.fullmatch(rf"(\w+)\({left}, {right}\)", value)
        if not call or call[1] not in mod.facts[name][1] or call[1] not in seen:
            continue
        target = mod.functions[call[1]]
        if params != _text(target.child_by_field_name("parameters")):
            continue
        if call[1] not in checked:
            checked[call[1]] = _optional_fields(target, left, right)
        remaining -= len(checked[call[1]]) * len(variants)
        if remaining < 0:
            return frozenset()
        for variant in variants:
            for field in checked[call[1]]:
                if (field, "") in mod.facts[call[1]][0]:
                    found.add((_variant(variant, subject[1], digest), digest(_root(field))))
    return frozenset(found)


def _constructed(mod: _Module, key: str, seen: set[str]) -> tuple[Node, list[Node]] | None:
    """Find the returned literal, possibly the first result of a partial parse."""
    fn = mod.functions[key]
    steps = _steps(fn)
    if not steps:
        return None
    tail = steps.pop()
    if tail.type == "struct_expression":
        return tail, steps
    result = re.fullmatch(r"Ok\((\w+)\)", _text(tail))
    source = re.fullmatch(r"\((\w+): &str\)", _text(fn.child_by_field_name("parameters")))
    if not result or not source:
        return None
    for i, step in enumerate(steps):
        parse = re.fullmatch(
            rf"let \({result[1]}, \w+(?:, \w+)?\) = (\w+)\({source[1]}\)\?;", _text(step)
        )
        if not parse or parse[1] not in seen or parse[1] not in mod.facts[key][1]:
            continue
        # A shadowing binding can replace the input before the call.
        if i and (
            i != 1
            or not re.fullmatch(
                rf"let {source[1]} = {source[1]}\.trim(?:_start|_end)?(?:\(\)|_matches\(' '\));",
                _text(steps[0]),
            )
        ):
            return None
        if any(re.search(rf"\b{result[1]}\b", _text(s)) for s in steps[i + 1 :]):
            return None
        helper = _steps(mod.functions[parse[1]])
        if len(helper) < 2 or not mod.facts[parse[1]][0]:
            return None
        success = re.fullmatch(r"Ok\(\((\w+), \w+(?:, \w+)?\)\)", _text(helper.pop()))
        bind = helper.pop()
        if (
            success
            and bind.type == "let_declaration"
            and _text(bind.child_by_field_name("pattern")) == success[1]
            and (literal := bind.child_by_field_name("value"))
            and literal.type == "struct_expression"
        ):
            return literal, helper
    return None


def _can_assign_in(node: Node) -> bool:
    """Follow simple branch results only. An enclosing exit discards the assignment."""
    if node.type != "block":
        return node.type in ("let_declaration", "expression_statement", "if_expression")
    if not node.named_child_count:
        return False
    tail = node.named_children[-1]
    if tail.type == "expression_statement":
        return bool(
            tail.named_children
            and tail.named_children[0].type in ("if_expression", "assignment_expression")
        )
    return bool(re.fullmatch(r"None|\(None, \w+\)", _text(tail)))


def _local_variants(steps: list[Node], fields: Node) -> dict[str, str]:
    """Only the final field may use the local outside initialization and guarded writes."""
    values: dict[str, str] = {}
    bindings: dict[str, Node] = {}
    mutable = set()
    for step in steps:
        if step.type != "let_declaration":
            continue
        if init := re.fullmatch(r"let (\w+) = (\w+::\w+);", _text(step)):
            values[init[1]] = init[2]
            bindings[init[1]] = step
        elif step == steps[0] and (
            pair := re.fullmatch(r"let \(mut (\w+), \w+\) = \w+\((\w+)\)\??;", _text(step))
        ):
            fn = step.parent.parent if step.parent else None
            if fn and _text(fn.child_by_field_name("parameters")) == f"({pair[2]}: &str)":
                mutable.add(pair[1])
                bindings[pair[1]] = step
    if not bindings:
        return {}
    uses: Counter[str] = Counter()
    pending = [(step, True) for step in steps]
    pending.append((fields, False))
    while pending:
        node, can_assign = pending.pop()
        if node.type in ("identifier", "shorthand_field_identifier"):
            name = _text(node).removeprefix("r#")
            binding = bindings.get(name)
            # The call in the initializer can name a helper shadowed by this binding.
            if binding and not binding.start_byte <= node.start_byte < binding.end_byte:
                uses[name] += 1
            continue
        if can_assign and node.type == "assignment_expression":
            name = _text(node.child_by_field_name("left"))
            value = _text(node.child_by_field_name("right"))
            block = node.parent.parent if node.parent else None
            if (
                name in mutable
                and node.start_byte >= bindings[name].end_byte
                and re.fullmatch(r"\w+::\w+", value)
                and block
                and block.parent
                and block.parent.type == "if_expression"
                and block.named_child_count == 1
                and values.get(name, value) == value
            ):
                values[name] = value
                continue
        can_assign = can_assign and _can_assign_in(node)
        pending.extend((child, can_assign) for child in node.named_children)
    # The caller requires a plain field initializer, accounting for the sole use.
    return {name: value for name, value in values.items() if uses[name] == 1}


def _stored(
    mod: _Module, key: str, seen: set[str], owner: str, digest: Callable[[str], bytes]
) -> frozenset[_Variant]:
    if not (result := _constructed(mod, key, seen)):
        return frozenset()
    literal, steps = result
    fields = literal.child_by_field_name("body")
    if not fields or fields.named_child_count > 32:
        return frozenset()
    if _text(literal.child_by_field_name("name")) != owner:
        return frozenset()
    assigned = _local_variants(steps, fields)
    values = set()
    for item in _items(fields):
        if item.type == "shorthand_field_initializer":
            field = value = _text(item)
        elif item.type == "field_initializer":
            field = _text(item.child_by_field_name("field"))
            value = _text(item.child_by_field_name("value"))
        else:
            return frozenset()
        variant = assigned.get(value, value)
        if re.fullmatch(r"\w+::\w+", variant):
            values.add(_variant(variant, field, digest))
    return frozenset(values)


def _evidence(
    key: str,
    owner: str,
    mod: _Module,
    root: _Module,
    digest: Callable[[str], bytes],
) -> Stage | None:
    """Check the target and at most two same-module calls beyond it."""
    seen = set()
    words = set()
    has_variant = False
    todo = [key]
    for _ in range(3):
        following: list[str] = []
        for callee in todo:
            if callee in seen or callee not in mod.functions:
                continue
            seen.add(callee)
            if len(seen) > 32 or callee in mod.imports:
                return None
            if callee not in mod.facts:
                mod.facts[callee] = _facts(mod.functions[callee])
            fields, calls = mod.facts[callee]
            for word, enum in fields:
                if not enum or (
                    mod.imports.get(enum) == "crate::" and word in root.types.get(enum, set())
                ):
                    words.add((digest(_root(word)), digest(enum)))
                    has_variant |= bool(enum)
            following.extend(calls)
        todo = following
    return Stage(
        mod.path,
        frozenset(words),
        _stored(mod, key, seen, owner, digest) if has_variant else frozenset(),
        _decisions(mod, key, seen, owner, digest) if has_variant else frozenset(),
    )


ModuleLoader = Callable[[str], _Module | None]


def rust_loader(
    catalog: FileCatalog, sources: Mapping[str, str], library: Node | None
) -> ModuleLoader | None:
    """Share verified syntax trees during construction. Never keep the loader in the catalog."""
    if not rust_package(catalog) or _LIB not in sources or not (parser := _parser()):
        return None
    rows = {d.qualified: d for group in catalog._owners.values() for d in group}
    counts = Counter(d.qualified for group in catalog._owners.values() for d in group)
    rows = {k: d for k, d in rows.items() if counts[k] == 1}
    modules: dict[str, _Module | None] = {}

    def load(name: str) -> _Module | None:
        path = "src/" + name + ".rs"
        if "src/" + name + "/mod.rs" in sources:
            return None
        if path not in modules and (text := sources.get(path)):
            root = library if path == _LIB else parser.parse(text.encode()).root_node
            modules[path] = _module(path, root, rows) if root else None
        return modules.get(path)

    return load


def stage_links(
    catalog: FileCatalog, load: ModuleLoader | None, digest: Callable[[str], bytes]
) -> dict[_Key, Stage | None]:
    if not load or not (entries := _entries(catalog)) or not (root := load("lib")):
        return {}
    return {key: _linked(key[0], row, root, load, catalog, digest) for key, row in entries.items()}
