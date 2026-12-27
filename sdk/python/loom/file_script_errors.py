"""Connect a guarded TypeScript exception to the import supplying one of its values."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Iterator, Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_behaviors import _parser
from loom.file_callbacks import _binding, _compact, _expr, _steps, _untouched
from loom.file_endpoints import _walk
from loom.file_intent import _COMMAND, paired_locations, sentences
from loom.file_selection import _OTHER_INTENT, _OTHER_OWNER, _locations, _ordered_anchors

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_ASK = re.compile(r"(?:where|how|what|which) ")
_OTHER = re.compile(
    r"\b(?:no|not|never|cannot|except|without|unless|excluding|instead|only|or|also|then|"
    r"neither|nor|else|other|references?|declarations?|definitions?|implements?|caller|callee)\b"
)
_ERROR = re.compile(r"\b(?:errors?|exceptions?)\b")
_NULLISH = re.compile(r"\b(?:undefined|null)\b")
_GENERATION = re.compile(
    r"\b(?:generate[sd]?|create[sd]?|makes?|made|builds?|built|produce[sd]?)\b"
)
_RANDOM = re.compile(r"\b(?:new|fresh|random)\b")
_REJECTION = re.compile(
    r"\b(?:triggers?|causes?|throw[sn]?|raise[sd]?|reject(?:s|ed)?|treat(?:s|ed)?|report(?:s|ed)?)\b"
)
_INSERTION = re.compile(r"\b(?:add(?:s|ed)?|includ(?:es?|ed)|insert(?:s|ed)?|put[st]?|show[sn]?)\b")
_MODE = re.compile(r"\b(?:build mode|environment|runtime mode)\b")
_DESCRIPTION = re.compile(r"\b(?:describ(?:es?|ed)|description|format(?:s|ted)?|representation)\b")


class ScriptError(NamedTuple):
    paths: tuple[str, str]
    rejects_null: bool
    caller: _Words
    message: _Words
    operation: _Words
    field: _Words
    entry: bytes = b""
    suggestion: _Words = frozenset()
    unary: bool = False
    probe_entries: _Words = frozenset()
    receivers: tuple[tuple[bytes, ...], ...] = ()


class _Request(NamedTuple):
    reverse: bool
    rejected: str
    report: _Words
    caller: _Words
    generated: _Words
    field: _Words = frozenset()
    entry: str = ""
    unary: bool = False


_CALL = re.compile(
    r"(?:When (?:I|we) (?:pass|supply|give) null to ([a-zA-Z_$][\w$]*), "
    r"(?:the )?(?:reported |displayed )?type (?:changes|differs)|"
    r"(?:Calling )?([a-zA-Z_$][\w$]*)\(null\) (?:reports|shows) a different type) "
    r"(?:between|in) (development|production) and (development|production)"
)
_FAILURE = re.compile(
    r"where (?:is )?(?:the )?(?:error|exception)(?: message)? with (?:the |an? )?([a-z]+) "
    r"(?:hint|suggestion|tip) (?:is )?(?:built|created|constructed|formatted|thrown)"
)
_CHOICE = re.compile(
    r"where (?:is )?(?:(?:that|the) )?(?:reported |displayed )?type (?:is )?"
    r"(?:chosen|selected|determined|computed|formatted)"
)


def _argument(query: str, terms: _Terms) -> _Request | None:
    """A named call pins the entry. Its hint must occur in the thrown error."""
    if not (pair := paired_locations(query)) or not (call := _CALL.fullmatch(pair.report)):
        return None
    if call[3] == call[4] or _OTHER_INTENT.search(query):
        return None
    for reverse in (False, True):
        error, helper = pair[1:][::-1] if reverse else pair[1:]
        failure = _FAILURE.fullmatch(error.lower())
        if failure and _CHOICE.fullmatch(helper.lower()) and (hint := frozenset(terms(failure[1]))):
            return _Request(
                reverse,
                "null",
                hint,
                frozenset(),
                frozenset(),
                entry=call[1] or call[2],
                unary=bool(call[2]),
            )
    return None


class _Probe(NamedTuple):
    reverse: bool
    entry: str
    receiver: tuple[bytes, ...]
    operation: _Words
    field: _Words


_ENTRY = re.compile(
    r"(?:^|,? )(?:(?:when |while )?(?:(?:i|we) (?:use|call|run)|using|calling|running)|with|in) "
    r"([a-z_$][\w$]*)(?:,? |$)",
    re.I,
)
_OBSERVATION = re.compile(
    r"(?:(?:an?|each|every|the|my|our) )?"
    r"(?P<receiver>[a-z]+(?: [a-z]+)?) (?:gets?|sees?|receives?|(?:is|are) (?:given|passed)) "
    r"(?:an? )?(?P<input>[a-z]+(?: [a-z]+){1,4}?)"
    r"(?: (?:at|on|during) (?:start[ -]?up|initiali[sz]ation|setup))?",
    re.I,
)
_VARIES = re.compile(rf"(?:{_RANDOM.pattern}|\b(?:different|distinct)\b) ")
_UNKNOWN = re.compile(r"\b(?:unknown|unfamiliar|unrecogni[zs]ed)\b")
_RESULT = re.compile(
    r"(?:(?:(?:its|their|the|that|this|each) )?(?:([a-z]+(?: [a-z]+)?)'s )?"
    r"(?:return(?:ed)? values?|results?|responses?)"
    r"|what (?:the |each )?([a-z]+(?: [a-z]+)?) returns?)"
    r"(?: (?:for|from|of|on) (?:this|that|the|each) (?:call|invocation|probe))?"
)


def _object(step: str, active: str, passive: str) -> str:
    """Preserve the complete object of a location request in either voice."""
    match = re.fullmatch(
        rf"(?:what|which (?:function|method|code|helper|file|module)) (?:{active}) (.+)"
        rf"|where (?:is|are) (.+) (?:{passive})",
        step,
    )
    return (match[1] or match[2]) if match else ""


def _input_field(text: str, terms: _Terms) -> tuple[_Words, _Words]:
    """The last noun names the field. Keep each modifier attached to its generator."""
    text = re.sub(r"^(?:an?|this|that|these|those|the|each) ", "", text)
    text = _UNKNOWN.sub("unknown", _VARIES.sub("", text, count=1))
    words = tuple(terms(text))
    if not re.fullmatch(r"[a-z]+(?: [a-z]+){0,3}", text) or len(words) != len(text.split()):
        return frozenset(), frozenset()
    return frozenset(words[:-1]), frozenset(words[-1:])


def _probe(query: str, terms: _Terms) -> _Probe | None:
    """Bind the observed input to its generator and the receiver to its checked result."""
    if (
        not (pair := paired_locations(query))
        or len(scope := _ENTRY.split(pair.report)) != 3
        or (scope[0] and scope[2])
        or not (report := _OBSERVATION.fullmatch(scope[0] or scope[2]))
        or _OTHER.search(query.lower())
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _ordered_anchors(query) not in ((), (scope[1],))
    ):
        return None
    description = report["input"].lower()
    if not (_VARIES.match(description) or _UNKNOWN.match(description)):
        return None
    operation, field = _input_field(description, terms)
    receiver = tuple(terms(report["receiver"]))
    if not operation or not field or len(receiver) != len(report["receiver"].split()):
        return None
    for reverse in (False, True):
        check, generator = pair[1:][::-1] if reverse else pair[1:]
        result = _object(check.lower(), "checks|validates|verifies", "checked|validated|verified")
        if not (value := _RESULT.fullmatch(result)):
            continue
        if subject := value[1] or value[2]:
            owner = tuple(terms(subject))
            if len(owner) != len(subject.split()) or owner != receiver[-len(owner) :]:
                continue
        target = _object(generator.lower(), _GENERATION.pattern, _GENERATION.pattern)
        if not target and (
            origin := re.fullmatch(r"where (?:do|does) (.+) come from", generator.lower())
        ):
            target = origin[1]
        purpose, key = _input_field(target, terms)
        if key == field and purpose <= operation:
            return _Probe(reverse, scope[1], receiver, operation, field)
    return None


def _request(query: str, terms: _Terms) -> _Request | _Probe | None:
    if len(query) > 256:
        return None
    if not _ERROR.search(query.lower()):
        return _probe(query, terms)
    if ask := _argument(query, terms):
        return ask
    parts = sentences(query)
    if (
        len(parts) not in (1, 2)
        or not re.fullmatch(r"[A-Za-z ,.?]+", query)
        or _OTHER.search(query.lower())
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _ordered_anchors(query)
        or re.search(r"\b[A-Z]{2,}\b", query)
        or (
            len(parts) == 2
            and (parts[0].asked or _COMMAND.match(parts[0].action) or _ASK.match(parts[0].lower))
        )
    ):
        return None
    steps = parts[-1].action.lower().split(" and ")
    values = set(_NULLISH.findall(query.lower()))
    if len(steps) != 2 or not all(_ASK.match(s) for s in steps) or len(values) != 1:
        return None
    rejected = values.pop()
    report = frozenset(terms(parts[0].text)) if len(parts) == 2 else frozenset()
    for reverse in (False, True):
        error, helper = steps[::-1] if reverse else steps
        if not _ERROR.search(error) or _ERROR.search(helper):
            continue
        if _GENERATION.search(helper) and _RANDOM.search(helper):
            if not _REJECTION.search(error) or not _NULLISH.search(error):
                continue
            # Keep the field and operation requested of the generator separate
            # from the call whose result failed the check.
            target = _RANDOM.sub("", _GENERATION.sub("", helper))
            target = re.sub(r"\b(?:helper|method|file|value)\b", "", target)
            source = _REJECTION.sub("", _NULLISH.sub("", _ERROR.sub("", error)))
            source = re.sub(r"\b(?:result|response|return|value|returns)\b", "", source)
            caller, generated = frozenset(terms(source)), frozenset(terms(target))
            if caller and len(generated) >= 2:
                field, sep, _ = target.partition(" for ")
                return _Request(
                    reverse,
                    rejected,
                    report,
                    caller,
                    generated,
                    frozenset(terms(field)) if sep else frozenset(),
                )
        if (
            _INSERTION.search(error)
            and re.search(r"\btype\b", error)
            and _MODE.search(helper)
            and _DESCRIPTION.search(helper)
            and report
        ):
            detail = _DESCRIPTION.sub("", _MODE.sub("", helper))
            detail = re.sub(r"\b(?:change|affect|determine|choose|control)s?\b", "", detail)
            source = _INSERTION.sub("", _ERROR.sub("", error))
            source = re.sub(r"\b(?:type|message)\b", "", source)
            if not set(terms(detail)):
                return _Request(reverse, rejected, report, frozenset(terms(source)), frozenset())
    return None


def _links(catalog: FileCatalog) -> Iterator[Link]:
    for link in catalog._links:
        if link.kind == "calls" and all(
            d.kind == "function"
            and d.path.endswith(".ts")
            and d.start > 0
            and d.qualified.startswith(d.path[:-3].replace("/", ".") + "::")
            for d in (link.caller, link.target)
        ):
            yield link


def can_trace_error(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    if not catalog._links or not (request := _request(query, terms)):
        return False
    if isinstance(request, _Probe):
        owners = catalog._owners.get(request.entry, ())
        return len(owners) == 1 and any(
            link.caller.path == owners[0].path
            and request.operation <= set(terms(link.target.name))
            and _locations(query, (link.caller.path, link.target.path))
            for link in _links(catalog)
        )
    words = request.caller | request.generated | request.report
    return any(
        (
            link.caller.name == request.entry
            if request.entry
            else not words.isdisjoint(terms(link.caller.name + " " + link.target.name))
        )
        and _locations(query, (link.caller.path, link.target.path))
        for link in _links(catalog)
    )


def script_error_paths(
    query: str, sites: tuple[ScriptError, ...], terms: _Terms
) -> tuple[str, ...]:
    if not sites or not (request := _request(query, terms)):
        return ()
    choices = set()
    for site in sites:
        if isinstance(request, _Probe):
            if (
                sha256(request.entry.encode()).digest() in site.probe_entries
                and request.field == site.field
                and request.operation <= site.operation
                and request.receiver in site.receivers
            ):
                choices.add(site.paths[::-1] if request.reverse else site.paths)
            continue
        if (
            site.rejects_null != (request.rejected == "null")
            or not request.field <= site.field
            or not request.caller <= site.caller
            or bool(site.field) != bool(request.generated)
            or not request.generated <= site.field | site.operation
            or (
                request.generated
                and (site.field.isdisjoint(request.generated) or not request.generated - site.field)
            )
        ):
            continue
        if request.entry:
            if (
                sha256(request.entry.encode()).digest() != site.entry
                or (request.unary and not site.unary)
                or not request.report <= site.suggestion
            ):
                continue
        elif request.report:
            support = request.report & (site.caller | site.message | site.operation)
            if (
                len(support) < 2
                or len(support) * 3 < len(request.report)
                or site.caller.isdisjoint(request.report)
            ):
                continue
            if not site.field and (
                len(support) < 3
                or len(support) * 2 < len(request.report)
                or not (site.message - site.caller) & request.report
            ):
                continue
        choices.add(site.paths[::-1] if request.reverse else site.paths)
    return _locations(query, choices.pop()) if len(choices) == 1 else ()


def _text(node: Node | None) -> str:
    return (node.text or b"").decode() if node else ""


def _field(node: Node, name: str) -> str:
    return _text(node.child_by_field_name(name))


def _children(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if not c.is_extra] if node else []


def _one(node: Node | None) -> Node | None:
    items = _children(node)
    return items[0] if len(items) == 1 else None


def _statement(node: Node | None) -> Node | None:
    return _one(node) if node and node.type == "statement_block" else node


def _args(node: Node) -> list[Node]:
    return _children(node.child_by_field_name("arguments"))


def _imports(root: Node) -> Iterator[tuple[str, str, str]]:
    for statement in root.named_children:
        if statement.type != "import_statement" or any(
            c.type == "type" for c in statement.children
        ):
            continue
        source = _field(statement, "source")[1:-1]
        for clause in statement.named_children:
            if clause.type != "import_clause":
                continue
            for item in clause.named_children:
                if item.type == "identifier":
                    yield source, "default", _text(item)
                elif item.type == "namespace_import":
                    yield source, "*", _text(_one(item))
                elif item.type == "named_imports":
                    for name in _children(item):
                        if name.type == "import_specifier" and name.children[0].type != "type":
                            imported = _field(name, "name")
                            yield source, imported, _field(name, "alias") or imported


def _local_import(root: Node, path: str, target: str, exported: str) -> str:
    matches = []
    seen = set()
    for source, name, alias in _imports(root):
        if alias in seen:
            return ""
        seen.add(alias)
        if name != exported or not source.startswith(("./", "../")):
            continue
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), source))
        if resolved.removesuffix(".ts") == target[:-3]:
            matches.append(alias)
    return matches[0] if len(matches) == 1 else ""


_GLOBALS = {"Math", "process", "crypto", "undefined", "Error", "TypeError", "RangeError"}


def _functions(root: Node) -> dict[str, Node]:
    """Only module-level executable declarations can satisfy an import."""
    if any(alias in _GLOBALS for _, _, alias in _imports(root)):
        return {}
    functions: dict[str, Node] = {}
    changed = set()
    for statement in root.named_children:
        node = statement.child_by_field_name("declaration") or statement
        if node.type == "expression_statement" and (step := _one(node)):
            if step.type == "assignment_expression":
                changed.add(re.split(r"[.\[]", _field(step, "left"), maxsplit=1)[0])
        elif node.type == "function_declaration":
            name = _field(node, "name")
            if name in functions or name in _GLOBALS:
                return {}
            functions[name] = node
        elif node.type in {"lexical_declaration", "variable_declaration"}:
            for item in _children(node):
                name = _field(item, "name")
                if name in _GLOBALS:
                    return {}
                value = item.child_by_field_name("value")
                if not value or node.children[0].type != "const":
                    continue
                if value.type == "arrow_function":
                    functions[name] = value
                elif value.type == "object" and _plain_fields(value):
                    for pair in _children(value):
                        fn = pair.child_by_field_name("value")
                        if fn and fn.type == "arrow_function":
                            functions[name + "::" + _field(pair, "key")] = fn
    return {
        name: fn
        for name, fn in functions.items()
        if name.split("::")[0] not in changed and not any(c.type == "async" for c in fn.children)
    }


def _plain_fields(obj: Node) -> bool:
    pairs = _children(obj)
    names = {_field(c, "key") for c in pairs if c.type == "pair"}
    return len(names) == len(pairs) and all(name.isidentifier() for name in names)


def _export(root: Node, name: str) -> str:
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        if _field(statement, "value") == name:
            return "default"
        decl = statement.child_by_field_name("declaration")
        if decl and decl.type == "lexical_declaration":
            decl = _one(decl)
        if decl and _field(decl, "name") == name:
            return "default" if any(c.type == "default" for c in statement.children) else name
    return ""


def _function(functions: dict[str, Node], row: _Declaration) -> Node | None:
    fn = functions.get(row.qualified.partition("::")[2])
    if fn and (fn.start_point.row + 1, fn.end_point.row + 1) == (row.start, row.end):
        return fn
    return None


def _unshadowed(fn: Node, local: str) -> bool:
    for node in _walk(fn):
        if node.type in (
            "required_parameter",
            "optional_parameter",
            "variable_declarator",
            "arrow_function",
            "function_declaration",
            "class_declaration",
        ):
            binding = (
                node.child_by_field_name("pattern")
                or node.child_by_field_name("parameter")
                or node.child_by_field_name("name")
            )
            if binding and (
                binding.type not in ("identifier", "type_identifier")
                or _text(binding) in {local, "undefined", "Error", "TypeError", "RangeError"}
            ):
                return False
        if node.type == "assignment_expression" and _field(node, "left").split(".")[0] == local:
            return False
    return True


def _guards(fn: Node, local: str) -> Iterator[tuple[Node, Node]]:
    """Consider direct checks and inline iteration, never a nested declaration."""
    if not _unshadowed(fn, local):
        return
    pending = [fn]
    while pending:
        block = pending.pop()
        for step in _steps(block):
            if step.type in ("return_statement", "throw_statement"):
                break
            if step.type == "if_statement":
                yield step, block
            elif (
                step.type == "expression_statement"
                and (call := _one(step))
                and call.type == "call_expression"
                and _field(call, "function").endswith(".forEach")
                and (args := _args(call))
                and args[0].type == "arrow_function"
            ):
                pending.append(args[0])


def _condition(guard: Node) -> tuple[str, Node] | None:
    check = _one(guard.child_by_field_name("condition"))
    if not check or check.type != "binary_expression":
        return None
    if _field(check, "operator") == "||":
        left = check.child_by_field_name("left")
        check = check.child_by_field_name("right")
        if (
            not left
            or not check
            or _field(left, "operator") != "!=="
            or _field(left, "left").split() != ["typeof", _field(check, "left")]
            or _field(left, "right") not in ("'object'", '"object"')
        ):
            return None
    if not check or check.type != "binary_expression" or _field(check, "operator") != "===":
        return None
    value = check.child_by_field_name("left")
    rejected = _field(check, "right")
    if value and value.type == "unary_expression" and _field(value, "operator") == "typeof":
        if rejected not in ("'undefined'", '"undefined"'):
            return None
        rejected = "undefined"
        value = value.child_by_field_name("argument")
    return (rejected, value) if value and rejected in ("null", "undefined") else None


def _escaped(fragment: str) -> str:
    """Keep word breaks and negations when decoding a static error string."""
    code = fragment[1:]
    if code in {"\r", "\n", "\r\n", "\u2028", "\u2029"}:
        return ""
    if code in {"n", "t", "r", "f", "b", "v", "0"}:
        return " "
    if re.fullmatch(r"(?:x[\da-fA-F]{2}|u(?:[\da-fA-F]{4}|\{[\da-fA-F]{1,6}\}))", code):
        value = int(code[1:].strip("{}"), 16)
        return chr(value) if value <= 0x10FFFF else " "
    return code if len(code) == 1 else " "


def _message(guard: Node) -> tuple[str, list[Node]] | None:
    statement = _statement(guard.child_by_field_name("consequence"))
    if not statement or statement.type != "throw_statement":
        return None
    error = _one(statement)
    if (
        not error
        or error.type != "new_expression"
        or _field(error, "constructor") not in ("Error", "TypeError", "RangeError")
        or len(_args(error)) != 1
    ):
        return None
    text, values = [], []
    pending = _args(error)
    while pending:
        node = pending.pop()
        if node.type == "binary_expression" and _field(node, "operator") == "+":
            pending.extend(reversed(_children(node)))
        elif node.type in ("template_string", "string"):
            for child in _children(node):
                if child.type == "string_fragment":
                    text.append(_text(child))
                elif child.type == "escape_sequence":
                    text.append(_escaped(_text(child)))
                elif child.type == "template_substitution" and (value := _one(child)):
                    text.append(" ")
                    values.append(value)
        elif node.type == "call_expression":
            text.append(" ")
            values.append(node)
        else:
            return None
    return "".join(text).replace("’", "'"), values


def _returned(fn: Node) -> Node | None:
    body = fn.child_by_field_name("body")
    if body and body.type == "statement_block":
        ret = _one(body)
        return _one(ret) if ret and ret.type == "return_statement" else None
    return body


def _no_args(fn: Node) -> bool:
    return not fn.child_by_field_name("parameter") and not _children(
        fn.child_by_field_name("parameters")
    )


def _fresh(fn: Node, functions: dict[str, Node]) -> bool:
    """Trace one local producer through string conversions to a fresh primitive."""
    value = _returned(fn)
    if not value or not _no_args(fn):
        return False
    if value.type == "template_string":
        substitutions = [c for c in _children(value) if c.type == "template_substitution"]
        value = _one(substitutions[0]) if len(substitutions) == 1 else None
    if value and value.type == "call_expression" and not _args(value):
        if helper := functions.get(_field(value, "function")):
            value = _returned(helper) if _no_args(helper) else None
    for _ in range(8):
        if not value or value.type != "call_expression":
            return False
        callee = value.child_by_field_name("function")
        if _text(callee) in ("Math.random", "crypto.randomUUID") and not _args(value):
            return True
        if not callee or _field(callee, "property") not in (
            "toString",
            "substring",
            "slice",
            "split",
            "join",
            "replace",
        ):
            return False
        value = callee.child_by_field_name("object")
    return False


def _first_argument(caller: Node, guard: Node, name: str) -> bool:
    """The rejection must still be reachable with null in the first parameter."""
    params = _children(caller.child_by_field_name("parameters"))
    if (
        not params
        or _field(params[0], "pattern") != name
        or any(p.child_by_field_name("value") for p in params)
    ):
        return False
    for step in _children(caller.child_by_field_name("body")):
        if step == guard:
            return True
        if not _other_type(step, name):
            return False
    return False


def _other_type(step: Node, name: str) -> bool:
    if step.type != "if_statement" or step.child_by_field_name("alternative"):
        return False
    check = _one(step.child_by_field_name("condition"))
    ret = _statement(step.child_by_field_name("consequence"))
    return bool(
        check
        and ret
        and ret.type == "return_statement"
        and re.fullmatch(
            rf"""(?:typeof\s+{re.escape(name)}\s*===\s*['"](?:function|string|number|boolean|undefined)['"]|"""
            rf"""{re.escape(name)}\s*===\s*(?:void\s+0|undefined))""",
            _text(check),
        )
    )


def _suggestion(text: str, terms: _Terms) -> _Words:
    words: set[bytes] = set()
    for sentence in re.split(r"[.!?;]", " ".join(text.split())):
        sentence = re.split(r"\b(?:instead of|rather than)\b", sentence, maxsplit=1, flags=re.I)[0]
        if re.search(r"\b(?:not|never|without|no|avoid)\b|n't\b", sentence, re.I):
            continue
        if match := re.search(
            r"\b(?:try|did you|consider|maybe|use|perhaps)\s+(.+)", sentence, re.I
        ):
            words.update(terms(match[1]))
    return frozenset(words)


def _mode(check: Node | None, named: bool) -> bool:
    return bool(
        check
        and check.type == "binary_expression"
        and _field(check, "operator") in ("===", "!==")
        and re.fullmatch(r"(?:process\.env\.\w+|import\.meta\.env\.MODE)", _field(check, "left"))
        and (label := check.child_by_field_name("right"))
        and label.type in ("string", "template_string")
        and _text(label)[1:-1]
        in (("development", "production") if named else ("development", "production", "test"))
    )


def _alternate(fn: Node, arg: str, named: bool) -> Node | None:
    """Follow the mode choice through either a conditional return or one reassignment."""
    choice = _returned(fn)
    if (
        choice
        and choice.type == "ternary_expression"
        and _mode(choice.child_by_field_name("condition"), named)
    ):
        for base, alt in (("consequence", "alternative"), ("alternative", "consequence")):
            if _field(choice, base).split() == ["typeof", arg]:
                return choice.child_by_field_name(alt)
    body = _children(fn.child_by_field_name("body"))
    if len(body) != 3:
        return None
    declaration, guard, ret = body
    initial = _one(declaration)
    if (
        declaration.type != "lexical_declaration"
        or declaration.children[0].type != "let"
        or not initial
        or initial.type != "variable_declarator"
        or not (key := _field(initial, "name"))
        or _field(initial, "value").split() != ["typeof", arg]
        or ret.type != "return_statement"
        or _text(_one(ret)) != key
        or guard.type != "if_statement"
        or guard.child_by_field_name("alternative")
        or not _mode(_one(guard.child_by_field_name("condition")), named)
    ):
        return None
    change = _one(_statement(guard.child_by_field_name("consequence")))
    if change and change.type == "assignment_expression" and _field(change, "left") == key:
        return change.child_by_field_name("right")
    return None


def _parameter(fn: Node) -> str:
    param = _one(fn.child_by_field_name("parameters"))
    return _field(param, "pattern") if param else _field(fn, "parameter")


def _describes(fn: Node, rejected: str, named: bool) -> bool:
    """The detailed formatter must return a label for the rejected input."""
    param = _parameter(fn)
    if not param:
        return False
    for step in _children(fn.child_by_field_name("body")):
        if step.type == "if_statement":
            check = _condition(step)
            ret = _statement(step.child_by_field_name("consequence"))
            if (
                check
                and check[0] == rejected
                and _text(check[1]) == param
                and ret
                and ret.type == "return_statement"
            ):
                return _text(_one(ret)) in (f"'{rejected}'", f'"{rejected}"')
        if step.type == "return_statement":
            break
        if named and not _other_type(step, param):
            return False
    choice = _returned(fn)
    return bool(
        choice
        and choice.type == "ternary_expression"
        and _field(choice, "condition").split() == [param, "===", rejected]
        and _field(choice, "consequence") in (f"'{rejected}'", f'"{rejected}"')
    )


def _formatter(fn: Node, functions: dict[str, Node], rejected: str, *, named: bool = False) -> bool:
    arg = _parameter(fn)
    if named and arg in _GLOBALS:
        return False
    call = _alternate(fn, arg, named)
    return bool(
        arg
        and call
        and call.type == "call_expression"
        and [_text(value) for value in _args(call)] == [arg]
        and (not named or _field(call, "function") != arg)
        and (detail := functions.get(_field(call, "function")))
        and _describes(detail, rejected, named)
    )


def _field_call(value: Node, callee: str) -> Iterator[str]:
    if value.type != "call_expression":
        return
    for obj in _args(value):
        if obj.type != "object" or not _plain_fields(obj):
            continue
        for pair in _children(obj):
            call = pair.child_by_field_name("value")
            if (
                call
                and call.type == "call_expression"
                and _field(call, "function") == callee
                and not _args(call)
            ):
                yield _field(pair, "key")


def _writes(node: Node) -> bool:
    return node.type in {
        "assignment_expression",
        "augmented_assignment_expression",
        "update_expression",
    } or (node.type == "unary_expression" and _field(node, "operator") == "delete")


def _copies_entries(loop: Node, source: str, keys: str, target: str) -> bool:
    """Follow the loop index through the key array to a same-key assignment."""
    init = loop.child_by_field_name("initializer")
    body = _steps(loop)
    if not init or len(body) < 2:
        return False
    index, start = _binding(init)
    key, item = _binding(body[0])
    if (
        not index
        or not key
        or len({index, key, source, keys, target}) != 5
        or start != "0"
        or _compact(loop.child_by_field_name("condition")) != f"{index}<{keys}.length"
        or _compact(loop.child_by_field_name("increment")) not in (f"{index}++", f"++{index}")
        or item != f"{keys}[{index}]"
    ):
        return False
    # An earlier diagnostic may read the item but must not change the copy or skip it.
    stops = {"break_statement", "continue_statement", "return_statement", "throw_statement"}
    for step in body[1:-1]:
        for node in _walk(step):
            if _writes(node) or node.type in stops:
                return False
            if node.type != "identifier":
                continue
            if _text(node) in (keys, target):
                return False
            if _text(node) == source and not (
                (lookup := node.parent)
                and _compact(lookup) == f"{source}[{key}]"
                and (test := lookup.parent)
                and _field(test, "operator") == "typeof"
            ):
                return False
    copy = body[-1]
    if copy.type == "if_statement":
        condition = _field(copy, "condition").replace('"', "'")
        if (
            copy.child_by_field_name("alternative")
            or condition.split() != ["(typeof", f"{source}[{key}]", "===", "'function')"]
            or not (assignment := _statement(copy.child_by_field_name("consequence")))
        ):
            return False
        copy = assignment
    return _expr(copy) == f"{target}[{key}]={source}[{key}]"


def _forwarded(steps: list[Node], source: str, target: str) -> bool:
    """Accept the original collection or a local map populated from that collection."""
    if not source:
        return False
    if source == target:
        return _untouched(steps, {source})
    keys = ""
    allocated = copied = False
    for step in steps:
        if step.type == "lexical_declaration" and step.children[0].type == "const":
            name, value = _binding(step)
            if value == f"Object.keys({source})" and name.isidentifier() and not keys:
                keys = name
                continue
            if name == target and value == "{}" and not allocated:
                allocated = True
                continue
            if copied and value == f"Object.keys({target})":
                continue
        if allocated and keys and not copied and step.type == "for_statement":
            if _copies_entries(step, source, keys, target):
                copied = True
                continue
        if not _untouched([step], {source, keys, target}):
            return False
    return copied


def _invokes(fn: Node, name: str) -> bool:
    """An exported entry can delegate the check to a local function."""
    steps = _steps(fn)
    for i, step in enumerate(steps):
        if step.type == "throw_statement":
            break
        if step.type == "try_statement":
            body = _steps(step)
            if len(body) != 1:
                continue
            step = body[0]
        if (
            step.type in ("expression_statement", "return_statement")
            and (call := _one(step))
            and call.type == "call_expression"
            and _field(call, "function") == name
            and (argument := _one(call.child_by_field_name("arguments")))
            and argument.type == "identifier"
            and _forwarded(steps[:i], _parameter(fn), _text(argument))
        ):
            return _unshadowed(fn, name)
        if step.type == "return_statement":
            break
    return False


def _entries(
    catalog: FileCatalog, root: Node, callers: dict[str, Node], guard: _Declaration
) -> _Words:
    prefix = guard.path[:-3].replace("/", ".") + "::"
    if guard.qualified != prefix + guard.name or any(
        _writes(n) for n in _walk(callers[guard.name])
    ):
        return frozenset()
    return frozenset(
        sha256(name.encode()).digest()
        for name, fn in callers.items()
        if len(rows := catalog._owners.get(name, ())) == 1
        and rows[0].kind == "function"
        and rows[0].path == guard.path
        and rows[0].qualified == prefix + name
        and _function(callers, rows[0]) == fn
        and (name == guard.name or _invokes(fn, guard.name))
        and _export(root, name)
    )


def _collection_read(step: Node, source: str) -> bool:
    """An earlier iteration must not expose the collection to its callback."""
    if _untouched([step], {source}) or _binding(step)[1] == f"Object.keys({source})":
        return True
    return bool(
        step.type == "expression_statement"
        and (call := _one(step))
        and call.type == "call_expression"
        and _field(call, "function") == f"{source}.forEach"
        and (callback := _one(call.child_by_field_name("arguments")))
        and callback.type == "arrow_function"
        and _parameter(callback)
        and _untouched([callback], {source})
    )


def _receivers(
    caller: Node,
    block: Node,
    value: Node,
    message: str,
    inserts: list[Node],
    terms: _Terms,
) -> tuple[tuple[bytes, ...], ...]:
    """Keep a qualified receiver intact. Only a keyed lookup can name an item of its own."""
    name = _field(value, "function")
    source, key = _parameter(caller), _parameter(block)
    if not name.isidentifier() or not source:
        return ()
    keyed = False
    if caller != block:
        args = block.parent
        steps = _steps(caller)
        if (
            not args
            or not (iteration := args.parent)
            or not (statement := iteration.parent)
            or statement not in steps
            or not all(_collection_read(s, source) for s in steps[: steps.index(statement)])
        ):
            return ()
        callee = _compact(iteration.child_by_field_name("function"))
        if callee == f"Object.keys({source}).forEach":
            body = _steps(block)
            if not key or not body or _binding(body[0]) != (name, f"{source}[{key}]"):
                return ()
            keyed = True
        elif callee != f"{source}.forEach":
            return ()
    if not keyed and name != key:
        return ()
    names = [tuple(terms(name))]
    subject = re.match(
        r"""(?:the |an? )?([a-z]+(?: [a-z]+){0,2}?) (for key ["']? ["']? )?returned\b""",
        message,
        re.I,
    )
    if not subject or subject[1].split()[-1].lower() != name.lower():
        return tuple(names)
    label = tuple(terms(subject[1]))
    names.append(label)
    if keyed and subject[2] and len(label) == 2 and inserts and _text(inserts[0]) == key:
        names.append(label[:1])
    return tuple(names)


def _sites(
    link: Link,
    root: Node,
    callers: dict[str, Node],
    module: Node,
    functions: dict[str, Node],
    catalog: FileCatalog,
    terms: _Terms,
) -> Iterator[ScriptError]:
    a, b = link.caller, link.target
    caller = _function(callers, a)
    target = _function(functions, b)
    if not caller or not target:
        return
    owner, *member = b.qualified.split("::")[1:]
    exported = _export(module, owner)
    if not exported or not (local := _local_import(root, a.path, b.path, exported)):
        return
    callee = ".".join([local, *member])
    # Classify the target once, even when the caller has many guards.
    fresh = _fresh(target, functions)
    labels = {value for value in ("null", "undefined") if _formatter(target, functions, value)}
    if not fresh and not labels:
        return
    # A detailed label for null differs from typeof null. For undefined the
    # two labels agree, so a change between builds would be unsupported.
    named = (
        "null" in labels
        and _export(root, a.name)
        and _formatter(target, functions, "null", named=True)
    )
    operation = frozenset(terms(b.name))
    entries = _entries(catalog, root, callers, a) if fresh else frozenset()
    for guard, block in _guards(caller, local):
        if not (check := _condition(guard)) or not (message := _message(guard)):
            continue
        rejected, value = check
        text, inserts = message
        paths = a.path, b.path
        message_words = frozenset(terms(text))
        if (
            value.type == "identifier"
            and any(
                node.type == "call_expression"
                and _field(node, "function") == callee
                and [_text(v) for v in _args(node)] == [_text(value)]
                for node in inserts
            )
            and rejected in labels
        ):
            names = frozenset(terms(a.name + " " + _text(value)))
            entry = b""
            if (
                named
                and len(inserts) == 1
                and rejected == "null"
                and _first_argument(caller, guard, _text(value))
            ):
                entry = sha256(a.name.encode()).digest()
            yield ScriptError(
                paths,
                rejected == "null",
                names,
                message_words,
                frozenset(),
                frozenset(),
                entry,
                _suggestion(text, terms) if entry else frozenset(),
                bool(entry and _one(caller.child_by_field_name("parameters"))),
            )
        if fresh:
            names = frozenset(terms(a.name + " " + _field(value, "function")))
            for field in _field_call(value, callee):
                # An empty field marks a formatter. A generator needs a searchable key.
                if not (key := frozenset(terms(field))):
                    continue
                yield ScriptError(
                    paths,
                    rejected == "null",
                    names,
                    message_words,
                    operation,
                    key,
                    probe_entries=entries,
                    receivers=_receivers(caller, block, value, text, inserts, terms),
                )


def script_errors(
    catalog: FileCatalog, sources: Mapping[str, str], terms: _Terms
) -> tuple[ScriptError, ...]:
    """Cap repeated work across links. Retain only path pairs, guard kind and term digests."""
    links = list(_links(catalog))
    if not links:
        return ()
    paths = [d.path for link in links for d in (link.caller, link.target)]
    if sum(len(sources[p]) for p in paths) > 1024 * 1024 or not (parser := _parser(".ts")):
        return ()
    parsed = {}
    for path in sorted(set(paths)):
        root = parser.parse(sources[path].encode()).root_node
        if not root.has_error:
            parsed[path] = root, _functions(root)
    result: list[ScriptError] = []
    for link in links:
        if link.caller.path not in parsed or link.target.path not in parsed:
            continue
        root, callers = parsed[link.caller.path]
        module, functions = parsed[link.target.path]
        result.extend(_sites(link, root, callers, module, functions, catalog, terms))
    return tuple(result)
