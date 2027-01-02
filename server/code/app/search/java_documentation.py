"""Keep Java behavior evidence with the ranked Javadoc that describes it."""

from __future__ import annotations

import re
from itertools import chain

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.java_context import (
    _CONSTANT,
    _LOCAL,
    _accepts,
    _argument,
    _compatible,
    _Method,
    _method,
    _production,
    _receiver,
    matches_receiver,
)
from server.code.app.search.java_members import _INERT, _LITERAL, _outcome, _owners, _request
from server.code.app.search.java_wrapper import _ACTION, _assignment_types, _complete_outline
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, continuation_prefix
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, budget_units

_LINK = re.compile(r"\{@link(?:plain)?\s+([A-Z]\w*)?#(\w+)(?=[(}\s])")
_METHOD_LINK = re.compile(r"\{@link(?:plain)?\s+#(\w+)\((\w+)\)(?=[}\s])")
_CHAIN = re.compile(r"(?<![\w$.])([a-z]\w*)((?:\.[a-z]\w*\s*\([^()]*\)){2,})")
OBJECT_CALLS = re.compile(r"(?<![\w$.])([a-z]\w*)(?: *\. *[a-z]\w* *\([^()]*\))+")
FURTHER_ACCESS = re.compile(r"\s*(?:\[|::|\.(?:[$<\w]|\s+(?:[$\w]+\s*\(|<)))")
_TYPE = re.compile(r"\b[A-Z]\w*\b")
_Methods = dict[str, tuple[str, str] | None]
_TYPE_ARGS = r"(?: *<[A-Z]\w*(?: *, *[A-Z]\w*)*>)?"


def _physical(u: CodeUnit, prefix: str = "") -> str:
    # A class outline also contains comments, but its line offsets skip method bodies.
    if (
        u.kind != "other"
        or u.symbol
        or u.elided
        or u.granularity != "unit"
        or u.start_line < 1
        or len(u.body) > MAX_BODY_CHARS
        or r"\u" in u.body
    ):
        return ""
    lines = retained_source_lines(
        dict(content=u.body, kind=u.kind, start_line=u.start_line, end_line=u.end_line)
    )
    body = "".join(lines or ())
    return body if prefix + body == u.body else ""


def _javadoc(u: CodeUnit) -> str:
    return _physical(u).strip() if u.body.lstrip().startswith("/**") else ""


def _class_doc(u: CodeUnit, ranked: list[CodeUnit]) -> str:
    """Check the declaration even when the comment crosses a chunk boundary."""
    doc = _javadoc(u)
    if not doc or u.via != "both" or not _production(u.path):
        return ""
    head, close, after = doc.partition("*/")
    if not close:
        following = [
            v
            for v in ranked[:_POOL_KEEP]
            if v.path == u.path and v.start_line == u.end_line + 1 and v.kind == "other"
        ]
        prefix = continuation_prefix("//") + doc.partition("\n")[0].strip() + "\n"
        if len(following) != 1:
            return ""
        after = _physical(following[0], prefix).partition("*/")[2]
    owner = u.path.rsplit("/", 1)[-1].removesuffix(".java")
    if not re.match(rf"\s*(?:public )?(?:final |abstract )?class {re.escape(owner)}\b", after):
        return ""
    return head


def _adjacent(ranked: list[CodeUnit], method: CodeUnit, parameter: str) -> tuple[int, ...]:
    # A name alone cannot distinguish overloads. A physical block ending on
    # the preceding line must also name the declaration's parameter.
    return tuple(
        i
        for i, u in enumerate(ranked)
        if u.path == method.path
        and u.end_line + 1 == method.start_line
        and (doc := _javadoc(u))
        and doc.endswith("*/")
        and doc.count("*/") == 1
        and re.search(rf"@param\s+{re.escape(parameter)}\b", doc)
    )


def _forwarded(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], seed: _Method, types: set[str]
) -> tuple[int, ...]:
    # Keep a unique private helper that receives an unchanged argument of
    # the type in the question. Other overloads must stay out of the group.
    params = {
        name: kind
        for kind, name in re.findall(
            r"[(,] *(?:final )?([A-Z]\w*) (\w+) *(?=[,)])", seed.declaration
        )
        if kind in types
    }
    matches = []
    path = ranked[seed.index].path
    for name, arg in _LOCAL.findall(seed.body):
        arg = arg.strip()
        if arg not in params or re.search(rf"\b{arg} *=(?!=)", seed.body):
            continue
        symbol = f"{module_scope(path)}::{seed.owner}.{name}"
        targets = [
            i
            for i, u in enumerate(chain(ranked, duplicates))
            if u.path == path and u.symbol == symbol
        ]
        if len(targets) != 1 or targets[0] >= min(len(ranked), _POOL_KEEP):
            continue
        i = targets[0]
        if (
            ranked[i].via == "both"
            and (target := _method(i, ranked[i]))
            and "private" in target.declaration.split()
            and re.search(rf"\b{name} *\( *(?:final )?{params[arg]} \w+ *\)", target.declaration)
            and len(docs := _adjacent(ranked, ranked[seed.index], arg)) == 1
        ):
            matches.append((seed.index, *docs, i))
    return matches[0] if len(matches) == 1 else ()


def _competing_overload(
    pool: list[CodeUnit], method: _Method, declarations: list[str], calls: list[list[str]]
) -> bool:
    # Compatibility alone cannot choose between widening, boxing and an
    # exact overload. Check all retained methods and the owner's outlines.
    pinned = pool[method.index]
    owner = pinned.symbol.rpartition(".")[0]
    kinds = [p.partition(" ")[0].removeprefix("java.lang.") for p in declarations]
    opening = re.compile(rf"\b{method.name}\s*\(")
    for u in pool:
        if u is pinned or u.path != pinned.path:
            continue
        if u.kind == "function" and unnumbered(u.symbol) == pinned.symbol:
            if not (other := _method(-1, u)):
                return True
            code = other.declaration
        elif u.kind == "class_skeleton" and unnumbered(u.symbol) == owner:
            if u.elided or len(u.body) > MAX_BODY_CHARS:
                return True
            code = _INERT.sub(" ", u.body)
        else:
            continue
        for match in opening.finditer(code):
            params, close, _ = code[match.end() :].partition(")")
            if not close:
                return True
            types = []
            for param in params.split(",") if params.strip() else []:
                # A simple type argument leaves the parameter count exact.
                # For matching arities a generic parameter is still ambiguous.
                parsed = re.fullmatch(
                    r"(?:final\s+)?(\w+(?:\.\w+)*(?:<[\w.]+>)?)\s+\w+", param.strip()
                )
                if not parsed:
                    return True
                types.append(parsed[1].removeprefix("java.lang."))
            # An outline repeats the method's own signature.
            if u.kind == "class_skeleton" and types == kinds:
                continue
            if len(types) != len(kinds):
                continue
            if any("<" in kind for kind in types) or any(
                all(_argument(kind, arg.strip()) for kind, arg in zip(types, args, strict=True))
                for args in calls
            ):
                return True
    return False


def _accepts_calls(
    method: _Method,
    text: str,
    pool: list[CodeUnit],
    flag: str = "",
    value: str = "",
    *,
    exact_literals: bool = False,
) -> bool:
    # A setup sentence can contradict the requested overload. Check every
    # explicit invocation, including calls with a receiver, before grouping.
    calls = []
    for call in re.finditer(rf"\b{method.name} *\(", text):
        args, close, _ = text[call.end() :].partition(")")
        if not close or not _compatible(method, args):
            return False
        calls.append(args.split(",") if args.strip() else [])
    if not calls:
        return True
    params = re.search(rf"\b{method.name} *\(([^()]*)\)", method.declaration)
    if not params or sum(map(len, calls)) > _MAX_NAMES:
        return False
    declarations = (
        [p.strip().removeprefix("final ") for p in params[1].split(",")]
        if params[1].strip()
        else []
    )
    if flag and declarations.count(f"boolean {flag}") != 1:
        return False
    for arguments in calls:
        for declaration, raw in zip(declarations, arguments, strict=True):
            arg = raw.strip()
            policy = declaration == f"boolean {flag}"
            if policy and arg not in {flag, value}:
                return False
            # _compatible checks literals and arity. A bare variable can
            # select a different overload even when its spelling is valid.
            kind = declaration.partition(" ")[0].removeprefix("java.lang.")
            if arg in {"", '""', "true", "false"} or re.fullmatch(r"[+-]?\d+", arg):
                # Widening can reach a more specific overload through a
                # reference type whose hierarchy is absent from this page.
                literal = {'""': "String", "true": "boolean", "false": "boolean"}.get(arg, "int")
                if exact_literals and kind != literal:
                    return False
                continue
            implied = kind if policy or _receiver(arg, kind) else ""
            if _variable_type(text, arg, implied=implied) != kind:
                return False
    return not _competing_overload(pool, method, declarations, calls)


def _policy(
    ranked: list[CodeUnit], doc: str, text: str, duplicates: list[CodeUnit]
) -> tuple[int, ...]:
    # A boolean argument can select an enum policy. Require the same constant in
    # a forwarded argument, a link in the class comment and the linked method.
    flags = re.findall(r"\b(\w+)(?: set to | *= *)(true|false)\b", text)
    if len(flags) != 1:
        return ()
    flag, value = flags[0]
    links = set(_LINK.findall(doc))
    methods = [
        m
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.path == ranked[0].path and u.via == "both" and (m := _method(i, u))
    ]
    choices: list[tuple[_Method, str]] = []
    for seed in methods:
        if not re.search(rf"\bboolean {flag}\b", seed.declaration) or re.search(
            rf"\b{flag} *=(?!=)", seed.body
        ):
            continue
        choices.extend(
            (seed, c[1 if value == "true" else 2])
            for name, args in _LOCAL.findall(seed.body)
            if name == seed.name
            for arg in args.split(",")
            if (c := re.fullmatch(rf"{flag} *\? *(\w+\.\w+) *: *(\w+\.\w+)", arg.strip()))
        )
    if len(choices) != 1:
        return ()
    source, constant = choices[0]
    if tuple(constant.split(".")) not in links:
        return ()
    pool = ranked + duplicates
    if not _accepts_calls(source, text, pool, flag, value):
        return ()
    local = set(_METHOD_LINK.findall(doc))
    targets = [
        m
        for m in methods
        if m.name != source.name
        and (param := re.search(rf"\b{m.name} *\( *(?:final )?(\w+) \w+ *\)", m.declaration))
        and (m.name, param[1]) in local
        and re.search(rf"(?<![\w$.]){re.escape(constant)}\b", m.body)
    ]
    if len(targets) != 1:
        return ()
    target = targets[0]
    if not _accepts_calls(target, text, pool):
        return ()
    unit = ranked[target.index]
    if any(u.path == unit.path and u.symbol == unit.symbol for u in duplicates):
        return ()
    return source.index, target.index


def _string_calls(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], request: str, calls: set[str], path: str
) -> tuple[int, ...]:
    # Bare calls in a comparison need a common owner. Inspect the duplicate
    # pool too, since another overload can win the single result slot.
    literals = re.findall(r'(?<![\w.])([a-z]\w*) *\( *"" *\)', request)
    if len(calls) < 2 or set(literals) != calls or request.count("(") != len(literals):
        return ()
    found: set[str] = set()
    docs: list[int] = []
    for u in chain(ranked, duplicates):
        name = u.symbol.rpartition(".")[2]
        if u.kind != "function" or name not in calls or not _production(u.path):
            continue
        if u.path != path or not (m := _method(-1, u)):
            return ()
        match = re.search(
            rf"\b{name} *\( *(?:final )?(?:java\.lang\.)?String (\w+) *\)", m.declaration
        )
        if match:
            if name in found:
                return ()
            found.add(name)
            docs.extend(_adjacent(ranked, u, match[1]))
    return tuple(docs) if found == calls and len(docs) == 1 else ()


def _variable_type(text: str, variable: str, *, implied: str = "") -> str:
    if not re.fullmatch(r"[a-z]\w*", variable):
        return ""
    matches = {t for t in _TYPE.findall(text) if _receiver(variable, t)}
    if implied:
        matches.add(implied)
    # Strip one nesting level at a time so that two generic declarations
    # cannot become one type followed by the second variable's name.
    generic = r"\b([A-Z]\w*) *< *(?=[A-Za-z_$?@>])[^;=()<>]*>"
    for _ in range(8):
        # Type arguments distinguish a declaration like MAP<?> from prose.
        matches.update(re.findall(rf"{generic}`? +`?{variable}\b", text))
        text, count = re.subn(generic, r"\1", text)
        if not count:
            break
    # Only a remaining pair signals deeper nesting. A bound like LIMIT < 5
    # says nothing about the receiver's type.
    if re.search(generic, text):
        return ""
    matches.update(_assignment_types(text, "", variable, variable) or ())
    text = text.replace("`", "")
    if re.search(rf"\bvar +{variable} *=(?! *new )", text):
        return ""
    # A phrase like "XML tree" may describe a format rather than a type.
    descriptions = re.findall(rf"\b([A-Z]\w*) +(?:(named|called) +)?{variable}\b", text)
    matches.update(kind for kind, named in descriptions if named or not kind.isupper())
    declared = re.findall(
        rf"\b([A-Z]\w*|boolean|byte|char|double|float|int|long|short)"
        rf"((?: *\[\])*) +{variable}\b *(?=[=):;,.]|$)",
        text,
    )
    matches.update(kind + dimensions for kind, dimensions in declared)
    # A var declaration can give the receiver's type only on the right.
    matches.update(
        name.rpartition(".")[2] for name in re.findall(rf"\b{variable} *= *new +([\w.]+)", text)
    )
    return matches.pop() if len(matches) == 1 else ""


def _link_signature(doc: str, owner: str, method: str) -> tuple[str, ...] | None:
    signatures: set[tuple[str, ...]] = set()
    for link in _LINK.finditer(doc):
        if (link[1] or "", link[2]) != (owner, method):
            continue
        signature = re.match(r"\(([^(){}]*)\)(?=[}\s])", doc[link.end() :])
        if not signature:
            return None
        params = []
        for param in signature[1].split(",") if signature[1].strip() else []:
            match = re.fullmatch(r"(\w+)(?:\s+\w+)?", param.strip())
            if not match:
                return None
            params.append(match[1])
        signatures.add(tuple(params))
    return signatures.pop() if len(signatures) == 1 else None


def _documented_overload(pool: list[CodeUnit], doc: str, method: str, peer: str) -> bool:
    # A class comment may link one signature and describe overloads taking
    # another type separately. Require that type link and a unique declaration.
    if not re.search(rf"\{{@link(?:plain)?\s+{peer}\}}\s+overloads?\b", doc):
        return False
    root = pool[0]
    return (
        sum(
            1
            for u in pool
            if u.path == root.path
            and u.symbol == f"{root.symbol}.{method}"
            and (m := _method(-1, u))
            and re.search(rf"\b{method} *\( *(?:final )?{peer} \w+ *\)", m.declaration)
        )
        == 1
    )


def _linked_peer(
    pool: list[CodeUnit],
    owners: dict[str, CodeUnit],
    text: str,
    request: str,
    calls: set[str],
    doc: str,
) -> tuple[int, ...]:
    # Each receiver must have one plausible class and an explicit link on
    # that class. A shared method name cannot identify the other receiver.
    pairs = re.findall(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*) *\(([^(){}]*)\)", request)
    if (
        request.count("(") != len(pairs)
        or len(pairs) != len(calls)
        or {name for _, name, _ in pairs} != calls
    ):
        return ()
    bindings = {receiver: _variable_type(text, receiver) for receiver, _, _ in pairs}
    root = pool[0].symbol.rpartition("::")[2]
    seen = set(bindings.values())
    if len(seen) != 2 or root not in seen or not seen.issubset(owners):
        return ()
    peer = (seen - {root}).pop()
    for receiver, method, args in pairs:
        owner = bindings[receiver]
        expected = _link_signature(doc, "" if owner == root else owner, method)
        values = args.split(",") if args.strip() else []
        if expected is None or len(expected) != len(values) or len(values) > _MAX_NAMES:
            return ()
        actual = tuple(_variable_type(text, arg.strip()) for arg in values)
        if actual != expected and not (
            owner == root and actual == (peer,) and _documented_overload(pool, doc, method, peer)
        ):
            return ()
    return (pool.index(owners[peer]),)


def _example_start(body: str) -> int | None:
    # Keep the entire paragraph or list item that introduces the example.
    if "*/" in body or not body.endswith("\n") or body.count("<pre>") != 1:
        return None
    before, _, code = body.partition("<pre>")
    blocks = list(re.finditer(r"(?m)^[ \t]*\*[ \t]*<(li|p)>", before))
    if not blocks:
        return None
    block = blocks[-1]
    close = f"</{block[1]}>"
    if close in before[block.end() :] or close not in code.partition("</pre>")[2]:
        return None
    return block.start()


def _base_clear(pool: list[CodeUnit], method: str) -> bool:
    """An inherited fixed-arity method can win over the visible varargs method."""
    root = pool[0]
    if len(root.body) > MAX_BODY_CHARS:
        return False
    header = _INERT.sub(" ", root.body).partition("{")[0]
    owner = re.escape(root.symbol.rpartition("::")[2])
    found = re.search(rf"\bclass\s+{owner}(?:\s+implements\s+([A-Z]\w*))?\s*$", header)
    if not found:
        return False
    if not (name := found[1]):
        return True
    outlines = [
        u for u in pool if u.kind == "class_skeleton" and unnumbered(u.symbol).endswith("::" + name)
    ]
    if len(outlines) != 1:
        return False
    base = outlines[0]
    if (
        base.path.rpartition("/")[:2] != root.path.rpartition("/")[:2]
        or base.elided
        or len(base.body) > MAX_BODY_CHARS
        or not _complete_outline(base.body)
    ):
        return False
    code = _INERT.sub(" ", base.body)
    return bool(
        re.search(rf"\binterface\s+{name}\s*{{", code) and not re.search(rf"\b{method}\s*\(", code)
    )


def _only_varargs(pool: list[CodeUnit], method: str, kind: str) -> bool:
    # A fixed-arity overload can win even when a varargs call would be legal.
    root = pool[0]
    declaration = (
        rf"\bpublic\s+(?:(?:static|final)\s+)*[\w.]+\s+{method}\s*\(\s*"
        rf"(?:final\s+)?(?:java\.lang\.)?{kind}\s*\.\.\.\s+\w+\s*\)\s*"
    )
    opening = re.compile(rf"\b{method}\s*\(")
    for u in pool:
        if u.path != root.path:
            continue
        symbol = unnumbered(u.symbol)
        if u.kind == "function" and symbol == f"{root.symbol}.{method}":
            if not (m := _method(-1, u)) or not re.fullmatch(declaration, m.declaration):
                return False
        elif u.kind == "class_skeleton" and symbol == root.symbol:
            if u.elided or len(u.body) > MAX_BODY_CHARS or r"\u" in u.body or '"""' in u.body:
                return False
            outline = _INERT.sub(" ", u.body)
            if len(opening.findall(outline)) != int(u is root):
                return False
            if u is root and not re.search(declaration + r"\{", outline):
                return False
    return _base_clear(pool, method)


def _literal_type(value: str) -> str:
    if value == '""':
        return "String"
    if value in {"true", "false"}:
        return "boolean"
    if re.fullmatch(r"[+-]?(?:0|[1-9][0-9]{0,8})", value):
        return "int"
    return ""


def _same_action(
    pool: list[CodeUnit],
    method: str,
    text: str,
    receiver: str,
    example: str,
    name: str,
    methods: _Methods,
) -> bool:
    """Only matching literal types can identify the same overload in an example."""
    signatures: set[tuple[str, ...]] = set()
    for source, obj in ((text, receiver), (example, name)):
        setup = _CHAIN.search(source)
        calls = list(re.finditer(rf"(?<![\w$.]){obj}\.{method}\s*\(", source))
        # A bare call or a differently qualified call can name another overload.
        if (
            not setup
            or not 1 <= len(calls) <= _MAX_NAMES
            or len(calls) != len(re.findall(rf"\b{method}\s*\(", source))
            or calls[0].start() < setup.end()
        ):
            return False
        for call in calls:
            args, close, _ = source[call.end() :].partition(")")
            if not close:
                return False
            kinds = []
            for argument in args.split(",") if args.strip() else []:
                if not (kind := _literal_type(argument.strip())):
                    return False
                kinds.append(kind)
            signatures.add(tuple(kinds))
    if len(signatures) == 1:
        return True
    # An outline can stop at an annotation and hide the entire signature.
    # Require one declaration in the name lookup as well as the visible varargs.
    root = pool[0]
    if methods.get(method) != (root.path, f"{root.symbol}.{method}"):
        return False
    types = {kind for signature in signatures for kind in signature}
    return len(types) == 1 and _only_varargs(pool, method, types.pop())


def complete_chains(text: str) -> list[tuple[str, str]]:
    """Do not equate a fluent sequence with a longer expression that shares its prefix."""
    calls = []
    for match in _CHAIN.finditer(text):
        # A nested argument, type argument or line break can stop the simple
        # matcher before the actual last call. A sentence may follow a period.
        if FURTHER_ACCESS.match(text, match.end()):
            return []
        calls.append((match[1], "".join(match[2].split())))
    return calls


def plain_receiver(text: str, receiver: str) -> bool:
    """Do not infer active calls on one object from comments, qualifiers or assignments."""
    text = text.replace("`", "")
    return not (
        any(token in text for token in ("//", "/*", "*/", "->", "::", "\\u"))
        or re.search(rf"\.\s*{receiver}\s*\.|\b{receiver}\s*=(?!=)", text)
    )


def same_object(text: str, receiver: str, owner: str) -> bool:
    # A bare invocation can be the real question. A receiver mentioned
    # outside a call can have a different type in a longer declaration.
    rest = OBJECT_CALLS.sub(" ", text).replace("`", "")
    rest = re.sub(rf"\b{re.escape(owner)} +(?:(?:named|called) +)?{receiver}\b", "", rest)
    return (
        not re.search(rf"[()]|\. *<|\b{receiver}\b", rest)
        and plain_receiver(text, receiver)
        and matches_receiver(text, receiver, owner)
    )


def _configured_example(
    pool: list[CodeUnit], head: CodeUnit, text: str, request: str, methods: _Methods
) -> tuple[int, ...]:
    """Match a fluent setup and operation in the example and a setting in its continuation."""
    page = pool[:_FIRST_PAGE]
    root = page[0]
    owner = root.symbol.rpartition("::")[2]
    if _example_start(head.body) is None or any(
        u.kind == "function" and u.symbol != f"{root.symbol}.{owner}" for u in page
    ):
        return ()
    chains = complete_chains(text)
    if len(chains) != 1:
        return ()
    receiver, setup = chains[0]
    # The operation must be separate from the configuration. A question
    # about a different object can still mention the setup in its premise.
    if not plain_receiver(text, receiver) or "=" in text or _CHAIN.search(request):
        return ()
    actions = set(re.findall(r"(?<![\w$.])(\w+)\s*\.\s*([a-z]\w*) *\(", request))
    if len(actions) != 1:
        return ()
    obj, action = actions.pop()
    # A word before a call, as in "For writer.send()", can look like a type.
    declarations = re.sub(rf"\b{receiver}(?=\.[a-z]\w* *\()", "", text)
    if obj != receiver or _variable_type(declarations, receiver) != owner:
        return ()
    example = head.body.partition("<pre>")[2].partition("</pre>")[0]
    example = re.sub(r"(?m)^[ \t]*\*[ \t]*", "", example)
    code = _INERT.sub(lambda m: " " if m[0].startswith("/") else m[0][0] * 2, example)
    constructed = re.compile(rf"\b{owner}\s+([a-z]\w*)\s*=\s*new\s+{owner}\s*\(")
    names = constructed.findall(code)
    if (
        len(names) != 1
        or not plain_receiver(constructed.sub("(", code), names[0])
        or not _same_action(pool, action, text, receiver, code, names[0], methods)
        or complete_chains(code) != [(names[0], setup)]
    ):
        return ()
    settings = re.findall(
        rf'(?<![\w$.]){receiver}\.([a-z]\w*) *\( *(true|false|""|[+-]?\d+) *\)', text
    )
    # _class_doc checked the prefix and class name. The declaration must
    # also start on the line that the leading outline identifies.
    for index, u in enumerate(page):
        if (
            u.path == head.path
            and u.kind == "other"
            and u.via == "both"
            and u.start_line == head.end_line + 1
        ):
            source = u.body.partition("\n")[2]
            tail, _, after = source.partition("*/")
            declaration = len(source) - len(after.lstrip())
            if u.start_line + source.count("\n", 0, declaration) != root.start_line:
                continue
            if any(
                method != action
                and method != setup[1:].partition("(")[0].strip()
                and (signature := _link_signature(tail, "", method))
                and len(signature) == 1
                and signature[0] == _literal_type(arg)
                for method, arg in settings
            ):
                return (index,)
    return ()


def _group(
    ranked: list[CodeUnit],
    duplicates: list[CodeUnit],
    reserved: tuple[int, ...],
    text: str,
    request: str,
    calls: set[str],
    methods: _Methods,
) -> tuple[int, ...]:
    page = ranked[:_FIRST_PAGE]
    root = page[0]
    types = set(_TYPE.findall(text))
    owners = _owners(page, text)
    if root not in owners.values():
        return ()
    pool = ranked + duplicates
    direct = [i for i in reserved if page[i].kind == "function"]
    names = {page[i].symbol.rpartition(".")[2] for i in direct}
    if calls <= names and not re.search(r"\.\w+ *\(", request):
        # A name can pin a different overload. Check the declaration that
        # would receive the body budget, even when a duplicate accepts the call.
        requested = [i for i in direct if page[i].symbol.rpartition(".")[2] in calls]
        if len(requested) != len(calls) or not all(
            (target := _method(i, page[i]))
            and _accepts(target, request, "")
            and _accepts_calls(target, text, pool)
            for i in requested
        ):
            return ()
        for i in direct:
            u = page[i]
            if (
                u.path == root.path
                and u.via == "both"
                and (m := _method(i, u))
                and re.search(rf"\b{m.owner}\.{m.name}\b(?! *\()", text)
                and _accepts_calls(m, text, pool)
                and (extra := _forwarded(ranked, duplicates, m, types))
            ):
                return (*extra, *(j for j in requested if j != i))

    # A fluent setup can name a different type than the queried getters.
    configured = set(re.findall(r"\b([A-Z]\w*\.\w+) *\([^()]*\)\.\w+ *\(", text))
    paths = {page[k].path for k in direct if page[k].symbol.rpartition("::")[2] in configured}
    for i, u in enumerate(page):
        if not (doc := _class_doc(u, ranked)):
            continue
        if u.path == root.path:
            if pair := _configured_example(pool, u, text, request, methods):
                return (*pair, i)
            if peer := _linked_peer(pool, owners, text, request, calls, doc):
                return (*peer, i)
            if (
                len(calls) == 1
                and not re.search(r"\.\w+ *\(", request)
                and (pair := _policy(ranked, doc, text, duplicates))
            ):
                return (*pair, i)
        elif paths:
            outlines = [
                j
                for j, v in enumerate(page)
                if v.path in paths
                and v.path != root.path
                and v in owners.values()
                and v.via == "both"
            ]
            if len(outlines) == 1 and (
                docs := _string_calls(ranked, duplicates, request, calls, u.path)
            ):
                return (*outlines, *docs)
    return ()


def _receiver_pair(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], text: str, request: str, calls: set[str]
) -> tuple[int, ...]:
    """A typed receiver and one ranked method can identify the second operation."""
    if len(calls) != 2 or not _outcome(request) or not asks_for_implementation(request):
        return ()
    sites = re.findall(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*) *\(", request)
    if (
        len(sites) != request.count("(")
        or len({obj for obj, _ in sites}) != 1
        or {name for _, name in sites} != calls
        or not (root := _method(0, ranked[0]))
        or root.name not in calls
    ):
        return ()
    receiver = sites[0][0]
    # A word resembling the class name is insufficient. Require one
    # explicit declaration, with no later assignment to this variable.
    if (
        # A line break after a dot can look like a sentence boundary.
        # Check the full text for qualifiers discarded by _request.
        re.search(rf"\. *{receiver} *\.", text)
        or re.search(rf"\. +{root.owner}{_TYPE_ARGS} +{receiver} *=", text)
        or not re.search(rf"(?<![\w$.]){root.owner}{_TYPE_ARGS} +{receiver} *=(?!=)", text)
        or len(re.findall(rf"\b{receiver} *=(?!=)", text)) != 1
        or _variable_type(text, receiver) != root.owner
    ):
        return ()
    owner = ranked[0].symbol.rpartition(".")[0]
    selected = [
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.path == ranked[0].path
        and u.symbol.rpartition(".")[0] == owner
        and u.symbol.rpartition(".")[2] in calls
    ]
    if len(selected) != 2 or selected[1] < _FIRST_PAGE:
        return ()
    pool = ranked + duplicates
    for i in selected:
        method = _method(i, ranked[i])
        if (
            not method
            or (i and method.name == root.name)
            or not re.search(r"\bpublic\b", method.declaration)
            or not _accepts_calls(method, text, pool, exact_literals=True)
        ):
            return ()
    return tuple(selected)


def _subclasses(pool: list[CodeUnit], owner: str) -> set[str]:
    # An intermediate superclass can declare no methods of its own.
    children: dict[str, set[str]] = {}
    extends = re.compile(r"\bclass\s+(\w+)(?:\s*<[^{}]+>)?\s+extends\s+(?:\w+\s*\.\s*)*(\w+)\b")
    for unit in pool:
        if (
            unit.kind == "class_skeleton"
            and unit.path.endswith(".java")
            and len(unit.body) <= MAX_BODY_CHARS
            and "extends" in unit.body
        ):
            code = _INERT.sub(" ", unit.body.removeprefix(continuation_prefix("//")))
            for name, parent in extends.findall(code):
                children.setdefault(parent, set()).add(name)
    seen: set[str] = set()
    todo = [owner]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo.extend(children.get(name, ()))
    return seen


def _return_contract(pool: list[CodeUnit], unit: CodeUnit, owner: str, method: str) -> bool:
    # A namesake can return the same type. Account for overloads in the
    # duplicate pool too, even if their outline missed the first page.
    opening = re.compile(rf"\b{method}\s*\(")
    returns = re.compile(rf"\b{owner}\s+{method}\s*\(")
    subclasses = _subclasses(pool, owner)
    override = re.compile(rf"\bpublic\b[^;{{}}]*\b{method}\s*\(\s*\)")
    annotation = re.compile(r"@[\w.]+\s*\([^()]*\)")
    for u in pool:
        if (
            u.kind == "function"
            and unnumbered(u.symbol).endswith("." + method)
            and _production(u.path)
        ):
            return False
        if u.kind != "class_skeleton" or not u.path.endswith(".java"):
            continue
        if len(u.body) > MAX_BODY_CHARS:
            return False
        if u.path != unit.path and method not in u.body:
            continue
        if (
            u.elided
            or u.granularity != "unit"
            or not 0 < u.start_line <= u.end_line
            or r"\u" in u.body
            or '"""' in u.body
        ):
            return False
        code = _INERT.sub(" ", u.body.removeprefix(continuation_prefix("//")))
        if u.path != unit.path:
            # A return-type annotation can contain arguments, including an array.
            code = annotation.sub(" ", code)
            if returns.search(code) or (
                (u.path == pool[0].path or unnumbered(u.symbol).rpartition("::")[2] in subclasses)
                and override.search(code)
            ):
                return False
        elif len(opening.findall(code)) != int(u is unit) or re.search(
            r"""["']|/\*|\*/|\b(?:class|interface|enum|record)\s+\w+|\bnew\s+[^;{}]+\)\s*{""",
            code.partition("\n")[2],
        ):
            return False
    # An outline can start mid-class. Require a complete comment followed by
    # the declaration itself, not a link, an example or a nearby method.
    body = unit.body.removeprefix(continuation_prefix("//"))
    header, _, source = body.partition("\n")
    if not re.fullmatch(rf"(?:public )?(?:abstract |final )?class {owner}\b[^{{}}]*{{\s*", header):
        return False
    declaration = re.compile(
        rf"\s*public\s+(?:final\s+)?(?:@\w+\s+)*{owner}\s+{method}\s*\(\s*\)\s*{{"
    )
    return any(
        doc[0].startswith("/**")
        and declaration.match(source, doc.end())
        and re.search(r"(?m)^[ \t]*\*?[ \t]*@return[ \t]+\S", doc[0][3:-2])
        for doc in _INERT.finditer(source)
    )


def _result_outline(pool: list[CodeUnit], text: str, request: str) -> tuple[int, ...]:
    """Prefer a documented no-argument call when the question observes its assigned value."""
    binding = re.search(
        r"(?<![\w$.])(?<!\. )([A-Z]\w*) ([a-z]\w*) *= *([a-z]\w*)\.([a-z]\w*) *\( *\)"
        r"(?=`?(?:[.;,] | [a-z]))",
        text,
    )
    if (
        not binding
        or len(re.findall(r"(?<![=!<>])=(?!=)", text)) != 1
        or _ACTION.search(text)
        or any(token in text for token in ("//", "/*", "->", "::", r"\u"))
    ):
        return ()
    owner, value, receiver, method = binding.groups()
    questions = request.replace(binding[0], "").rstrip("?").split("?")
    if (
        value == receiver
        or not re.search(rf"(?<![\w$.]){value}\b", questions[0])
        or "(" in questions[0]
        or not _variable_type(text, receiver, implied=owner)
        or any(
            not re.search(r"\b(?:after|following) (?:the|this|that) call\b", part, re.I)
            for part in questions[1:]
        )
        or text.count("(") != 1 + sum(part.count("(") for part in questions[1:])
        or text.count("(") > 2
        or len(re.findall(rf"\b{method} *\(", text)) != 1
    ):
        return ()
    target = _owners(pool, text).get(owner)
    if (
        not target
        or target is pool[0]
        or target.via != "both"
        or not target.unit_id
        or len({u.unit_id for u in pool}) != len(pool)
        or not _production(target.path)
        or target.symbol != f"{module_scope(target.path)}::{owner}"
    ):
        return ()
    index = pool.index(target)
    # The first hit for a file keeps its place under file decay. A later hit
    # could leave the page, blocking a group that would otherwise fit.
    if any(u.path == target.path for u in pool[:index]):
        return ()
    return (index,) if _return_contract(pool, target, owner, method) else ()


def select_documentation(
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
    reserved: tuple[int, ...],
    methods: _Methods,
) -> tuple[tuple[int, ...], str]:
    """Use physical evidence from the same bounded ranking, before file decay."""
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    page = ranked[:_FIRST_PAGE]
    if (
        len(page) < _FIRST_PAGE
        or len(ranked) + len(duplicates) > 3 * _POOL
        or page[0].kind not in ("class_skeleton", "function")
        or not _production(page[0].path)
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or (page[0].kind == "class_skeleton" and not asks_for_implementation(query))
        or not asks_for_behavior_source(query)
    ):
        return (), ""
    text = _LITERAL.sub(lambda m: m[0][0] * 2, query)
    request = _request(text)
    if page[0].kind == "function":
        # A factory in an introductory declaration supplies the input.
        # Keep the original text for receiver and overload checks.
        request = re.sub(
            rf"^(?i:given|with) (?:final )?[A-Z]\w*{_TYPE_ARGS} [a-z]\w* *= *\w+\.\w+\([^()]*\), +"
            r"(?=(?i:what|which|how|does|will)\b)",
            "",
            request,
        )
    calls = called_names(request)
    result = page[0].kind == "class_skeleton" and not reserved and "=" in text
    if not request or (not calls and not result) or len(calls) > 3:
        return (), ""
    paths = {u.path.rsplit("/", 1)[-1]: u.path for u in page}
    for u in chain(ranked, duplicates):
        if u.namespace or (
            u.path.endswith(".java") and paths.get(u.path.rsplit("/", 1)[-1], u.path) != u.path
        ):
            return (), ""
    selected = (
        _receiver_pair(ranked, duplicates, text, request, calls)
        if page[0].kind == "function"
        else _group(ranked, duplicates, reserved, text, request, calls, methods)
    )
    if not selected and result:
        selected = _result_outline(ranked + duplicates, text, request)
        request = query
    if not selected:
        return (), ""
    ids = tuple(ranked[i].unit_id for i in selected)
    if not group_subject(request, page + [ranked[i] for i in selected], ids):
        return (), ""
    return selected, request


def _short_outline(u: CodeUnit) -> CodeUnit | None:
    # Keep the full explanation once, then one marker per hidden body. No
    # source line is removed, so the original outline span still applies.
    if (
        u.kind != "class_skeleton"
        or u.elided
        or u.granularity != "unit"
        or len(u.body) > MAX_BODY_CHARS
        or '"""' in u.body
        or r"\u" in u.body
    ):
        return None
    marker = "\n" + _ELIDE_DEFAULT
    first, found, rest = u.body.partition(marker)
    code = _INERT.sub("", u.body)
    if (
        not found
        or marker not in rest
        or "/*" in code
        or "*/" in code
        or code.count(marker) != u.body.count(marker)
    ):
        return None
    return u.model_copy(update={"body": first + found + rest.replace(marker, "\n# …\n")})


def _linked_prefix(doc: CodeUnit, methods: list[CodeUnit]) -> CodeUnit | None:
    # End on a paragraph boundary after both supporting links. Only the
    # physical, unprefixed comment can provide line numbers for this window.
    if len(methods) != 2 or any(m.path != doc.path for m in methods):
        return None
    pair = [m for u in methods if (m := _method(-1, u))]
    if len(pair) != 2:
        return None
    names = {m.name for m in pair}
    shared = set.intersection(*(set(_CONSTANT.findall(m.body)) for m in pair))
    text = doc.body.partition("*/")[0]
    matches = [link for link in _LINK.finditer(text) if not link[1] and link[2] in names]
    modes = [link for link in _LINK.finditer(text) if f"{link[1]}.{link[2]}" in shared]
    if not matches or len({link.groups() for link in modes}) != 1:
        return None
    anchor = max(matches[-1].end(), modes[0].end())
    end = re.search(r"</(?:p|dd)>[ \t]*\r?\n", text[anchor:])
    if not end:
        return None
    body = text[: anchor + end.end()]
    return doc.model_copy(
        update={
            "body": body,
            "end_line": doc.start_line + body.count("\n") - 1,
            "signature": "",
            "description": "",
            "granularity": "window",
        }
    )


def fit_documentation(
    page: list[CodeUnit], group: tuple[int, ...], budget: int
) -> tuple[list[CodeUnit], int] | None:
    """Only replace the served page when the whole group fits beside every card."""
    docs = [i for i in group if _javadoc(page[i])]
    if not docs and group == tuple(range(_FIRST_PAGE)):
        # The contract for a pair of delegated calls can be in the outline itself.
        index = 0
        replacement = _short_outline(page[index])
    elif len(docs) == 1:
        index = docs[0]
        rest = [i for i in group if i != index]
        if len(rest) == 1 and page[rest[0]].kind == "other":
            unit = page[index]
            start = _example_start(unit.body)
            if start is None:
                return None
            replacement = unit.model_copy(
                update={
                    "body": unit.body[start:],
                    "start_line": unit.start_line + unit.body.count("\n", 0, start),
                    "signature": "",
                    "description": "",
                    "granularity": "window",
                }
            )
        elif len(rest) == 1:
            index = rest[0]
            replacement = _short_outline(page[index])
        else:
            replacement = _linked_prefix(page[index], [page[i] for i in rest])
    else:
        return None
    if replacement is None:
        return None
    trial = page.copy()
    trial[index] = replacement
    units, used = budget_units(trial, budget, body_group=group)
    if len(units) != len(page) or not all(units[i].body and not units[i].elided for i in group):
        return None
    return units, used
