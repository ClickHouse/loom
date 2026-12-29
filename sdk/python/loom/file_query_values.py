"""Follow a repeated parameter from a registration mode to the first decoded value."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import unquote_plus

from loom.file_intent import location_request
from loom.file_options import (
    GoLoader,
    _body,
    _child,
    _constructed,
    _fields,
    _imports,
    _items,
    _nodes,
    _parser,
    _rebound,
    _receiver,
    _stored_call,
    _text,
    go_package,
)
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _ordered_anchors, _root, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_links import Link
    from loom.file_options import _Decl

_BAD_ESCAPE = re.compile(r"%(?![A-Fa-f0-9]{2})")
_IGNORED = re.compile(
    r"(?:skip(?:s|ped|ping)?|drop(?:s|ped|ping)?|ignor(?:e[ds]?|ing)|discard(?:s|ed|ing)?)"
)
_TAKEN = re.compile(
    r"(?:(?:return|select|pick)(?:s|ed|ing)?|choos(?:es?|ing)|chosen|us(?:e[ds]?|ing))"
)
_ITEMS = {"value", "entry", "field", "item", "parameter"}
_NOISE = {"a", "an", "the", "is", "are", "does", "it", "get", "gets", "url", "query"}
_CALL = re.compile(
    r'(?<![\w.])((?:[A-Z]\w*\.)?[A-Z]\w*)\(\s*"([\w~-]+)"(?:\s*,\s*"([\w.~-]+)")?\s*\)'
)
_USE = re.compile(
    r"(?:(?:(?:my|our|the|an?) )?(\w+) (?:calls?|uses?|invokes?|called|used|invoked)"
    r"|with|using|calling|invoking)?",
    re.I,
)


class _Sample(NamedTuple):
    text: str
    key: str
    first_valid: str


def _example(report: str) -> _Sample | None:
    """One key, a bad first value, and at least one unambiguously decodable alternative."""
    samples = [s for s in report.split() if any(c in s for c in "%=&")]
    if len(samples) != 1:
        return None
    fields = samples[0].strip(",`'").split("&")
    if len(fields) < 2 or not all(re.fullmatch(r"[\w~-]+=[\w.~%+-]+", f) for f in fields):
        return None
    keys, values = zip(*(f.split("=") for f in fields), strict=True)
    if (
        len(set(keys)) != 1
        or not _BAD_ESCAPE.search(values[0])
        or any(map(_BAD_ESCAPE.search, values[1:]))
    ):
        return None
    return _Sample(samples[0], keys[0], unquote_plus(values[1]))


def _excluded_method(prose: str, name: str) -> bool:
    """Distinguish skipping a call from a method skipping a malformed input."""
    text = prose.replace("::", ".").replace(name, "@").lower()
    glue = (_NOISE - {"it"}) | {
        "call",
        "calling",
        "use",
        "using",
        "method",
        "to",
        "of",
        "was",
        "been",
    }
    words = [w for w in re.findall(r"\w+|@", text) if w not in glue and not w.endswith("ly")]
    for i, verb in enumerate(words):
        if not _IGNORED.fullmatch(verb):
            continue
        after = words[i + 1 :]
        if after and after[0] in {"@", "it"}:
            return True
        if i and words[i - 1] in {"@", "it"} and verb.endswith("ed"):
            # A past-tense verb can also have the method as its active subject.
            if after and after[0] == "first":
                after = after[1:]
            if not _malformed(after[:2]):
                return True
    return False


def _registration(context: str, sample: _Sample, catalog: FileCatalog) -> tuple[str, int] | None:
    """A receiver in prose can disambiguate an unqualified call with literal arguments."""
    call = _CALL.search(context)
    if call and (call[2] != sample.key or (call[3] and call[3] != sample.first_valid)):
        return None
    if not call or "." in call[1]:
        # Keep the original qualified-name context. Only a complete, checked call
        # can consume arguments. A separate parenthetical phrase is prose.
        prose = context if not call else context[: call.start()] + call[1] + context[call.end() :]
        names = _ordered_anchors(prose)
        if len(names) != 1 or (call and names[0] != call[1]) or _excluded_method(prose, names[0]):
            return None
        prose = re.sub(r" \([a-zA-Z]+(?: [a-zA-Z]+)+\)", "", prose)
        if re.search(r'[()"=]', prose):
            return None
        return names[0], (2 if call[3] else 1) if call else 0
    before = context[: call.start()].strip(" `")
    after = context[call.end() :].strip(" `,.").lower()
    if after not in {"", "with", "for", "on", "i get", "i receive"} or not (
        subject := _USE.fullmatch(before)
    ):
        return None
    rows = catalog._matches(call[1])
    if subject[1] and subject[1].lower() not in {"i", "we", "it"}:
        rows = [
            r
            for r in rows
            if r.qualified.count("::") == 2
            and r.qualified.split("::")[1].lower() == subject[1].lower()
        ]
    if len(rows) != 1 or rows[0].qualified.count("::") != 2:
        return None
    return rows[0].qualified.partition("::")[2].replace("::", "."), 2 if call[3] else 1


def _operand(phrase: str, verb: re.Pattern[str]) -> list[str]:
    """Only an active or passive action on this operand can supply the evidence."""
    words = [word for word in phrase.split() if word not in _NOISE]
    if words and verb.fullmatch(words[0]):
        return words[1:]
    if words and verb.fullmatch(words[-1]):
        return words[:-1]
    return []


def _malformed(bad: list[str]) -> bool:
    return (
        len(bad) == 2
        and bad[0] in {"bad", "invalid", "malformed", "broken"}
        and (bad[1] == "entries" or bad[1].removesuffix("s") in _ITEMS | {"escape", "encoding"})
    )


def _operation(clause: str) -> str:
    if _malformed(_operand(clause, _IGNORED)):
        return "continue"
    good = _operand(clause, _TAKEN)
    if (
        len(good) == 3
        and good[0] == "first"
        and good[1] in {"valid", "usable", "good", "decodable"}
        and good[2] in _ITEMS
    ):
        return "return"
    return ""


def _decision(body: str) -> bool:
    parts = re.split(r" (?:when|if) ", body)
    choice = re.fullmatch(r"(?:decide|determine)s? one (\w+) to (\w+)", parts[0])
    if not choice or choice[1] not in _ITEMS or not _TAKEN.fullmatch(choice[2]):
        return False
    if len(parts) == 1:
        return True
    condition = [w for w in parts[1].split() if w not in _NOISE]
    return (
        len(parts) == 2
        and len(condition) == 5
        and condition[0] == "first"
        and condition[1] in _ITEMS | {"one"}
        and condition[2] in {"has", "contains"}
        and _malformed(condition[3:])
    )


def _choice(action: str) -> str | None:
    body, sep, stage = action.lower().partition(" for ")
    if sep and not re.fullmatch("[a-z]+ing", stage):
        return None
    body = re.sub(r"^(?:where|(?:which|what) (?:file|code|function|method|line)) ", "", body)
    if subject := re.match(r"does the ([a-z]+)er ", body):
        if sep:
            return None
        stage, body = subject[1], body[subject.end() :]
    return _root(stage) if _sequence(body, single=True) else None


def _sequence(body: str, *, single: bool = False) -> bool:
    clauses = re.split(r",? (and(?: then)?|before|then|after) ", body)
    if single and len(clauses) == 1:
        return bool(_operation(body) or _decision(body.removeprefix("does it ")))
    if len(clauses) != 3:
        return False
    left, order, right = clauses
    if order == "after":
        left, right = right, left
    return (_operation(left), _operation(right)) == ("continue", "return")


def _reported_choice(query: str, catalog: FileCatalog, *, cold: bool) -> str | None:
    """An unnamed registration needs the receiver, processing stage and both outcomes."""
    if (
        "query " not in query.lower()
        or "percent " not in query.lower()
        or not (ask := location_request(query))
        or not any(m.path.endswith(".go") for m in catalog._modules)
        or not re.fullmatch(
            r"(?:a|the|my) (?:url )?query (?:parameter|field|key) "
            r"(?:(?:occurs|appears) (?:twice|more than once)|is repeated),? (?:and|but) "
            r"(?:the|its) first (?:value|entry) (?:has|contains) (?:a|an) "
            r"(?:bad|malformed|broken|invalid) percent (?:escape|encoding)",
            ask.report.lower(),
        )
        or not (
            action := re.fullmatch(
                r"[Ww]here does (?:the )?([A-Za-z][a-z]+) ([a-z]{4,}ing) (.+)", ask.action
            )
        )
    ):
        return None
    receiver, stage, body = action.groups()
    body = re.sub(
        r"\b(?:take|pick|return|select|choose) the first (?:one|value|entry) it can decode$",
        "return the first decodable value",
        body,
    )
    if not _sequence(body):
        return None
    owner = receiver.capitalize()
    rows = catalog._owners.get(owner, ())
    if (
        not go_package(catalog)
        or len(rows) != 1
        or rows[0].kind != "struct"
        or (
            receiver != owner
            and any(name != owner and name.casefold() == receiver for name in catalog._owners)
        )
    ):
        # An unresolved receiver still rules out a plain word match.
        return None if cold else ""
    # A missing call can rule out a deferred read. A filename match
    # still cannot decide the question on its own.
    if cold and (
        not 1 <= len(catalog._links) <= 256
        or not any(
            link.kind == "calls" and link.caller.qualified.rpartition("::")[0] == rows[0].qualified
            for link in catalog._links
        )
    ):
        return None
    return _label(owner, _root(stage), 0)


def query_request(query: str, catalog: FileCatalog, *, cold: bool = False) -> str | None:
    """Check a named registration or a report of both outcomes before a source read."""
    if len(query) > 256:
        return None
    if "%" not in query or "&" not in query:
        choice = _reported_choice(query, catalog, cold=cold)
        return None if cold and choice and _parser() is None else choice
    # A query string delimiter and an indirect object are not separate location requests.
    text = re.sub(r"(?<!\S)\?(?=[\w~-]+=)", "", query)
    text = re.sub(r"\b(?:which|what) (?=\w+ to )", "one ", text, flags=re.I)
    if (
        not (ask := location_request(text))
        or not (sample := _example(ask.report))
        or (stage := _choice(ask.action)) is None
        or not go_package(catalog)
        or not 1 <= len(catalog._links) <= 256
    ):
        return None
    context = ask.report.replace(sample.text, "")
    if (
        not (registration := _registration(context, sample, catalog))
        or not re.fullmatch(r"[A-Z]\w*\.[A-Z]\w*", registration[0])
        or _OTHER_INTENT.search(context)
        or _EXCLUSION.search(context)
        or re.search(
            r"\b(?:or|not|never|instead|except|no|disabled|removed)\b|n't\b", context, re.I
        )
        or len(rows := catalog._matches(registration[0])) != 1
        or not any(
            link.kind == "calls"
            and link.caller.path == rows[0].path
            and link.caller.qualified.rpartition("::")[0] == rows[0].qualified.rpartition("::")[0]
            for link in catalog._links
        )
        or (cold and _parser() is None)
    ):
        return None
    return _label(registration[0].replace(".", "::"), stage, registration[1])


def _skip(step: Node, condition: str) -> bool:
    return (
        step.type == "if_statement"
        and _child(step, "condition") == condition
        and not step.child_by_field_name("initializer")
        and not step.child_by_field_name("alternative")
        and [_text(n) for n in _body(step, "consequence")] == ["continue"]
    )


def _decode(binding: Node, guard: Node, value: str) -> str:
    names = re.fullmatch(r"(\w+), (\w+)", _child(binding, "left"))
    if (
        binding.type != "short_var_declaration"
        or not names
        or _child(binding, "right") != f"url.QueryUnescape({value})"
        or not _skip(guard, names[2] + " != nil")
    ):
        return ""
    return names[1]


def _split(step: Node, left: str, right: str, *, pair: bool) -> bool:
    """The prefix and the unexamined suffix must use the same delimiter position."""
    call = (
        rf"bytes\.IndexByte\({left}, '='\)" if pair else rf'bytes\.IndexAny\({left}, "(?:&;?|;&)"\)'
    )
    index = re.fullmatch(rf"(\w+) := {call}", _child(step, "initializer"))
    if (
        (pair and step.child_by_field_name("alternative"))
        or not index
        or _child(step, "condition") != index[1] + " >= 0"
    ):
        return False
    i = index[1]
    cut = f"{left}, {right} = {left}[:{i}], {left}[{i}+1:]"
    other = [] if pair else [f"{right} = {right}[:0]"]
    return [_text(n) for n in _body(step, "consequence")] == [cut] and [
        _text(n) for n in _body(step, "alternative")
    ] == other


def _inputs(
    steps: list[Node], prefix: list[Node], raw: str, wanted: str, imports: set[str]
) -> tuple[str, str] | None:
    clause = _text(_items(steps[-2])[0])
    if len(steps) == 2 and len(prefix) == 1 and '"strings"' in imports:
        pair = re.fullmatch(rf'_, (\w+) := range strings\.Split\({raw}, "&"\)', clause)
        if pair and (
            cut := re.fullmatch(
                rf'(\w+), (\w+), _ := strings\.Cut\({pair[1]}, "="\)', _text(prefix[0])
            )
        ):
            return cut[1], cut[2]
        return None
    if (
        len(steps) != 3
        or '"bytes"' not in imports
        or not (init := re.fullmatch(rf"(\w+) := \[\]byte\({raw}\)", _text(steps[0])))
        or clause != f"len({init[1]}) > 0"
        or len(prefix) < 4
        or not (first := re.fullmatch(rf"(\w+) := {init[1]}", _text(prefix[0])))
        or first[1] == init[1]
        or not _split(prefix[1], first[1], init[1], pair=False)
    ):
        return None
    key = first[1]
    rest = prefix[2:]
    if _skip(rest[0], f"len({key}) == 0"):
        rest.pop(0)
    if _skip(rest[-1], f"len({key}) < len({wanted})"):
        rest.pop()
    if (
        len(rest) == 2
        and (value := re.fullmatch(r"var (\w+) \[\]byte", _text(rest[0])))
        and _split(rest[1], key, value[1], pair=True)
    ):
        return f"string({key})", f"string({value[1]})"
    return None


def _scan(fn: Node, imports: set[str]) -> bool:
    """Both decoding failures continue the loop. Success returns the decoded value immediately."""
    steps = _body(fn)
    params = re.fullmatch(r"\((\w+)(?: string)?, (\w+) string\)", _child(fn, "parameters"))
    if (
        not params
        or not re.fullmatch(r"\((?:\w+ )?string, (?:\w+ )?bool\)", _child(fn, "result"))
        or len(steps) not in (2, 3)
        or steps[-2].type != "for_statement"
        or _text(steps[-1]) != 'return "", false'
        or len(loop := _body(steps[-2])) < 7
        or not (args := _inputs(steps, loop[:-6], params[1], params[2], imports))
        or _rebound(fn, "url", "strings", "bytes", "string", "len", "true", "false", "nil")
        or _rebound(steps[-2], params[2])
        # A short declaration can assign to a name already bound by the split.
        or _rebound(loop[-6], args[1].removeprefix("string(").removesuffix(")"))
    ):
        return False
    key = _decode(loop[-6], loop[-5], args[0])
    value = _decode(loop[-3], loop[-2], args[1])
    return bool(
        key
        and value
        and _skip(loop[-4], key + " != " + params[2])
        and _text(loop[-1]) == f"return {value}, true"
    )


class _Mode(NamedTuple):
    field: str
    value: str
    selector: str
    packed: bool


def _mode(method: Node, scan: str, imports: set[str]) -> _Mode | None:
    """A method on the constructed type reads the raw query only in this mode."""
    recv, _ = _receiver(method)
    body = _body(method)
    if not recv or len(body) not in (4, 5) or _text(body[-1]) != 'return ""':
        return None
    guard = re.fullmatch(
        rf'if {recv}\.(\w+) != (\w+) \{{ return "" \}}', " ".join(_text(body[0]).split())
    )
    call = re.fullmatch(
        rf"(\w+), (\w+) := {scan}\((\w+)\.URL\.RawQuery, ([\w.]+)\)", _text(body[-3])
    )
    if not guard or not call or _rebound(method, scan, guard[2], "strings"):
        return None
    value, ok, req, key = call.groups()
    if _child(method, "parameters") != f"({req} *http.Request)":
        return None
    if len(body) == 5:
        if (
            '"strings"' not in imports
            or not key.isidentifier()
            or not (
                match := re.fullmatch(
                    rf'{key} := strings\.SplitN\({recv}\.(\w+), "=", 2\)\[0\]', _text(body[1])
                )
            )
        ):
            return None
    elif not (match := re.fullmatch(rf"{recv}\.(\w+)", key)):
        return None
    success = " ".join(_text(body[-2]).split())
    if success not in (
        f"if {ok} {{ return {value} }}",
        f'if {ok} {{ return {key} + "=" + {value} }}',
    ):
        return None
    return _Mode(guard[1], guard[2], match[1], len(body) == 5)


class _Slots(NamedTuple):
    mode: int
    selector: int
    arity: int


def _slots(fn: Node, mode: str, typ: str, selector: str) -> _Slots | None:
    params = _items(fn.child_by_field_name("parameters"))
    if any(len(p.children_by_field_name("name")) != 1 for p in params):
        return None
    names = [(_child(p, "name"), _child(p, "type")) for p in params]
    if (mode, typ) not in names or (selector, "string") not in names:
        return None
    return _Slots(names.index((mode, typ)), names.index((selector, "string")), len(params))


def _initial(fn: Node, value: str) -> str:
    """A constructor can save its original input before editing a local copy."""
    if not value.isidentifier():
        return ""
    for step in reversed(_body(fn)[:-1]):
        if any(
            _child(expr, "operator") == "&" and _child(expr, "operand").strip("() ") == value
            for expr in _nodes(step, "unary_expression")
        ):
            return ""
        if _rebound(step, value):
            if step.type != "short_var_declaration" or _child(step, "left") != value:
                return ""
            value = _child(step, "right")
            if not value.isidentifier():
                return ""
    return value


def _siblings(root: Node | None, selected: str, scripts: Mapping[str, str]) -> set[str]:
    """Only successive implicit values in one iota block prove distinct modes."""
    # A package declaration can hide iota even from a different file.
    if any(re.search(r"(?<!= )\biota\b", text) for text in scripts.values()):
        return set()
    for block in _items(root):
        if block.type != "const_declaration":
            continue
        specs = _items(block)
        if not specs or not re.fullmatch(r"\w+(?: \w+)? = iota", _text(specs[0])):
            continue
        names = {_child(specs[0], "name"), *map(_text, specs[1:])}
        if selected in names and all(name.isidentifier() for name in names):
            return names - {selected, "_"}
    return set()


def _unchanged(steps: list[Node], recv: str, tag: str, siblings: set[str]) -> bool:
    """Allow a pending error check or a branch confined to other modes."""
    for step in steps:
        if (
            step.type != "if_statement"
            or step.child_by_field_name("initializer")
            or step.child_by_field_name("alternative")
        ):
            return False
        guard = _child(step, "condition")
        if error := re.fullmatch(rf"({recv}\.\w+) != nil", guard):
            if [_text(n) for n in _body(step, "consequence")] != ["return " + error[1]]:
                return False
        elif not all(
            (test := re.fullmatch(rf"{tag} == (\w+)", condition)) and test[1] in siblings
            for condition in guard.split(" || ")
        ):
            return False
    return True


def _accepts(fn: Node, tag: str, selected: str, selector: str) -> bool:
    """A constructor may inspect the mode or selector without rejecting the requested input."""
    keys = {selector}
    for step in _body(fn)[:-1]:
        if step.type == "short_var_declaration" and _child(step, "left").isidentifier():
            if keys.intersection(re.findall(r"\w+", _child(step, "right"))):
                keys.add(_child(step, "left"))
        for branch in _nodes(step, "if_statement"):
            # The error message may include the key even when the guard does not test it.
            guard = _child(branch, "initializer") + " " + _child(branch, "condition")
            if keys.intersection(re.findall(r"\w+", guard)) and re.search(
                r"\b(?:return|panic)\b", _text(branch)
            ):
                return False
        if not re.search(rf"\b(?:{tag}|{selected})\b", _text(step)):
            continue
        if re.search(r"\b(?:return|panic)\b", _text(step)):
            return False
        for ident in _nodes(step, "identifier"):
            if _text(ident) != tag:
                continue
            test = ident.parent
            if (
                not test
                or not test.parent
                or test.parent.type != "if_statement"
                or test.parent.child_by_field_name("condition") != test
                or not re.fullmatch(rf"{tag} (?:==|!=) \w+", _text(test))
            ):
                return False
    return True


def _forwarded(
    decls: dict[str, _Decl], link: Link, owner: str, mode: _Mode, siblings: set[str]
) -> _Slots | None:
    """Trace the mode and selector back to the method that stores the constructed result."""
    caller = decls.get(link.caller.qualified.partition("::")[2])
    ctor = decls.get(link.target.name)
    if (
        not caller
        or caller.row != link.caller
        or not ctor
        or ctor.row != link.target
        or not (bridge := decls.get(_receiver(caller.node)[1]))
        or not (created := _constructed(decls, ctor))
    ):
        return None
    obj, fields = created
    types = _fields(obj)
    if obj.row.name != owner or types.get(mode.selector) != "string" or mode.field not in types:
        return None
    typ = types[mode.field]
    value = _initial(ctor.node, fields.get(mode.field, ""))
    selector = _initial(ctor.node, fields.get(mode.selector, ""))
    slots = _slots(ctor.node, value, typ, selector)
    if (
        not slots
        or not _accepts(ctor.node, value, mode.value, selector)
        or not (stored := _stored_call(decls, bridge, caller.node, ctor.row.name, obj))
    ):
        return None
    args, before = stored
    if len(args) != slots.arity:
        return None
    tag, key = _text(args[slots.mode]), _text(args[slots.selector])
    if not (params := _slots(caller.node, tag, typ, key)):
        return None
    recv, _ = _receiver(caller.node)
    local = {_child(p, "name") for p in _items(caller.node.child_by_field_name("parameters"))}
    return params if _unchanged(before, recv, tag, siblings - local - {recv}) else None


def _direct_call(step: Node) -> Node | None:
    if step.type == "if_statement":
        init = step.child_by_field_name("initializer")
        values = _items(init.child_by_field_name("right")) if init else []
    elif step.type == "return_statement" and _items(step):
        values = _items(_items(step)[0])
    elif step.type == "expression_statement":
        values = _items(step)
    else:
        return None
    return values[0] if len(values) == 1 and values[0].type == "call_expression" else None


def _label(method: str, stage: str, arity: int) -> str:
    return f"{method}|{stage}|{arity}"


def _registers(method: Node, name: str, slots: _Slots, mode: _Mode) -> tuple[int, ...]:
    """Zero denotes the named method. Concrete calls must also match the forwarded arguments."""
    recv, _ = _receiver(method)
    target = recv + "." + name
    params = _items(method.child_by_field_name("parameters"))
    if not recv or len(params) != 1 or _text(method).count(target + "(") != 1:
        return ()
    source = _child(params[0], "name")
    if (
        not source
        or _rebound(method, mode.value, "len")
        or _rebound(method.child_by_field_name("body"), recv, source)
    ):
        return ()
    pair = ""
    steps = _body(method)
    for i, step in enumerate(steps):
        if step.type == "for_statement":
            clause = _text(_items(step)[0])
            loop = re.fullmatch(r"(\w+) := 0; \1 < (\w+); \1(?:\+\+| \+= ([1-9]\d*))", clause)
            if (
                not loop
                or i not in (1, 2)
                or len(_body(step)) != 1
                or _text(steps[0]) != f"{loop[2]} := len({source})"
            ):
                return ()
            if i == 2 and (
                not loop[3]
                or steps[1].type != "if_statement"
                or steps[1].child_by_field_name("initializer")
                or steps[1].child_by_field_name("alternative")
                or _child(steps[1], "condition") != f"{loop[2]}%{loop[3]} != 0"
            ):
                return ()
            if loop[3] == "2" and params[0].type == "variadic_parameter_declaration":
                pair = f'{source}[{loop[1]}]+"="+{source}[{loop[1]}+1]'
            source += f"[{loop[1]}]"
            step = _body(step)[0]
        elif i:
            continue
        if not (call := _direct_call(step)) or _child(call, "function") != target:
            continue
        if step.type == "if_statement":
            init = step.child_by_field_name("initializer")
            err = _child(init, "left") if init else ""
            if (
                not err
                or _child(step, "condition") != err + " != nil"
                or step.child_by_field_name("alternative")
                or [_text(n) for n in _body(step, "consequence")]
                not in (["return " + err], ["return " + recv])
            ):
                return ()
        args = _items(call.child_by_field_name("arguments"))
        if len(args) != slots.arity or _text(args[slots.mode]) != mode.value:
            return ()
        key = _text(args[slots.selector])
        if key != source and not (
            mode.packed
            and re.fullmatch(
                rf'{re.escape(source)}\s*\+\s*"="\s*\+\s*(?:\w+\[[\w+]+\]|\w+|"[^"]*")', key
            )
        ):
            return ()
        if [_text(n) for n in steps[i + 1 :]] not in ([], ["return nil"], ["return " + recv]):
            return ()
        if (
            len(params[0].children_by_field_name("name")) == 1
            and _child(params[0], "type") == "string"
        ):
            if pair and key.replace(" ", "") == pair:
                return 0, 2
            if not i and params[0].type == "parameter_declaration" and key == source:
                return 0, 1
        return (0,)
    return ()


def _stages(decls: dict[str, _Decl], owner: str, getter: str) -> set[str]:
    stages = {""}
    for d in decls.values():
        recv, cls = _receiver(d.node)
        if cls != owner or len(steps := _body(d.node)) != 1:
            continue
        param = re.fullmatch(r"\((\w+) \*http.Request\)", _child(d.node, "parameters"))
        if param and (
            use := re.fullmatch(
                rf"return (?:\w+\.)*(\w+)\({recv}\.{getter}\({param[1]}\)\)", _text(steps[0])
            )
        ):
            stages.update(_spelling(use[1])[:1])
    return stages


def _distinct_modes(root: Node | None, mode: str) -> set[str]:
    # Decimal literals in separate declarations need no constant evaluator.
    constants = {
        literal[1]: literal[2]
        for item in _items(root)
        if item.type == "const_declaration"
        and (literal := re.fullmatch(r"const (\w+) = (0|[1-9][0-9]*)", _text(item)))
    }
    if mode not in constants:
        return set()
    return {name for name, value in constants.items() if value != constants[mode]}


def _sole_mode_call(root: Node, helpers: dict[str, _Slots], mode: str, distinct: set[str]) -> bool:
    count = 0
    checked: dict[Node, set[str]] = {}
    for selector in _nodes(root, "selector_expression"):
        if not (slots := helpers.get(_child(selector, "field"))):
            continue
        call = selector.parent
        if (
            not call
            or call.type != "call_expression"
            or call.child_by_field_name("function") != selector
        ):
            return False
        args = _items(call.child_by_field_name("arguments"))
        if len(args) != slots.arity:
            return False
        actual = _text(args[slots.mode])
        if actual == mode:
            count += 1
            continue
        # A variable or shadowed constant can select this same mode.
        scope = call
        while scope.parent and scope.parent != root:
            scope = scope.parent
        if actual not in distinct:
            return False
        checked.setdefault(scope, set()).add(actual)
    return count == 1 and not any(_rebound(scope, *names) for scope, names in checked.items())


def _exclusive_construction(
    roots: list[Node | None], ctor: str, owner: str, mode: _Mode, helpers: int
) -> bool:
    # Every registration must use the known constructor. Count the name at
    # its definition and each forwarding call, and the mode argument once.
    references = literals = arguments = 0
    for tree in roots:
        if not tree:
            return False
        for node in _nodes(tree, "identifier", "type_identifier", "field_identifier"):
            name, parent = _text(node), node.parent
            if not parent:
                return False
            if name == ctor:
                references += 1
            if name == owner:
                if parent.type == "composite_literal":
                    literals += 1
                elif parent.type not in ("type_spec", "pointer_type"):
                    return False
            if name == mode.value:
                if parent.type == "argument_list":
                    arguments += 1
                elif parent.type not in ("const_spec", "binary_expression"):
                    return False
            # Elided literals and changes to a copy can bypass the type name.
            if name == mode.field and parent.type == "selector_expression":
                expr = parent.parent
                if (
                    expr
                    and expr.type == "expression_list"
                    and expr.parent
                    and expr == expr.parent.child_by_field_name("left")
                ):
                    return False
    return references == helpers + 1 and literals == arguments == 1


def _sole_registration(
    scripts: Mapping[str, str],
    decls: dict[str, _Decl],
    bridges: list[tuple[Link, _Slots]],
    owner: str,
    mode: _Mode,
    distinct: set[str],
) -> bool:
    # Inspect all helpers together. A call can compete even if the enclosing
    # method has no current catalog row or its arguments could not be traced.
    if not 1 <= len(bridges) <= 16:
        return False
    first = bridges[0][0]
    path = first.caller.path
    ctor = first.target.name
    helpers = {link.caller.name: slots for link, slots in bridges}
    if len(helpers) != len(bridges) or any(
        link.caller.path != path or link.target != first.target for link, _ in bridges
    ):
        return False
    if any(name in text for file, text in scripts.items() if file != path for name in helpers):
        return False
    roots = {d.row.path: d.node.parent for d in decls.values()}
    root = roots.get(path)
    if not root or any(
        (ctor in text or owner in text or mode.value in text) and file not in roots
        for file, text in scripts.items()
    ):
        return False
    return _exclusive_construction(
        list(roots.values()), ctor, owner, mode, len(helpers)
    ) and _sole_mode_call(root, helpers, mode.value, distinct)


def query_sites(
    catalog: FileCatalog, scripts: Mapping[str, str], load: GoLoader, digest: Callable[[str], bytes]
) -> dict[bytes, str]:
    if not scripts or not go_package(catalog) or not 1 <= len(catalog._links) <= 256:
        return {}
    candidates = {p for p, s in scripts.items() if "QueryUnescape" in s and "continue" in s}
    if not candidates:
        return {}
    decls = load()
    roots = {d.row.path: d.node.parent for d in decls.values() if d.row.path in candidates}
    if roots.keys() != candidates:
        return {}
    scans = [
        (path, n)
        for path, root in roots.items()
        for n in _items(root)
        if "QueryUnescape" in _text(n)
        and any(
            _child(call, "function").endswith(".QueryUnescape")
            for call in _nodes(n, "call_expression")
        )
        and any(_nodes(n, "continue_statement"))
    ]
    if len(scans) != 1:
        return {}
    path, fn = scans[0]
    imports = _imports(fn.parent)
    scan = _child(fn, "name")
    if (
        not {'"net/url"', '"net/http"'} <= imports
        or not (decoder := decls.get(scan))
        or decoder.node != fn
        or not _scan(fn, imports)
    ):
        return {}
    readers = [
        (d, m) for d in decls.values() if d.row.path == path and (m := _mode(d.node, scan, imports))
    ]
    if len(readers) != 1:
        return {}
    reader, mode = readers[0]
    owner = _receiver(reader.node)[1]
    siblings = _siblings(fn.parent, mode.value, scripts)
    distinct = siblings | _distinct_modes(fn.parent, mode.value)
    stages = _stages(decls, owner, reader.row.name)
    found: dict[bytes, str] = {}
    bridges = [
        (link, slots)
        for link in catalog._links
        if link.kind == "calls"
        and link.target.path == path
        and (slots := _forwarded(decls, link, owner, mode, siblings))
    ]
    sole: bool | None = None
    for link, slots in bridges:
        host = link.caller.qualified.split("::")[-2]
        for key, api in decls.items():
            if api.row.path != link.caller.path or not key.startswith(host + "::"):
                continue
            for arity in _registers(api.node, link.caller.name, slots, mode):
                if not arity and sole is None and any(stages):
                    sole = _sole_registration(scripts, decls, bridges, owner, mode, distinct)
                for stage in stages:
                    label = digest(_label(key, stage, arity))
                    found[label] = path if label not in found else ""
                    # The receiver alone cannot distinguish multiple registrations.
                    if not arity and stage:
                        label = digest(_label(host, stage, 0))
                        found[label] = path if sole and label not in found else ""
    return found
