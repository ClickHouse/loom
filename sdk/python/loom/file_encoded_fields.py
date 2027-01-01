"""Follow a converted list item or an inferred filename into an encoded field."""

from __future__ import annotations

import ast
import re
from enum import Enum, auto
from typing import TYPE_CHECKING, NamedTuple

from loom.file_flow_roles import _ordinary
from loom.file_intent import paired_locations
from loom.file_keyed_records import private
from loom.file_lookups import _assigned, _body
from loom.file_validators import _bindings, _name

if TYPE_CHECKING:
    from collections.abc import Mapping

    from loom.file_intent import LocationPair
    from loom.file_links import Link


class Field(Enum):
    REPEATED = auto()
    FILENAME = auto()

    @staticmethod
    def candidate(link: Link) -> bool:
        return (
            link.kind == "calls"
            and link.target.kind == "function"
            and link.caller.kind in ("method", "function")
            and link.target.path.endswith(".py")
            and link.caller.path.endswith(".py")
            and link.caller.path != link.target.path
            and not {"encode", "form", "multipart", "upload", "urlencode"}.isdisjoint(
                link.caller.name.split("_")
            )
        )


_ARTICLE = r"(?i:the|my|our|a)"
_INPUT = r"(?:list|sequence) of ([a-z]+)"
_FORM_NAME = rf"{_ARTICLE} (?:url-?encoded )?form(?: submission| body| data| request)?"
_WIRE = r"([a-zA-Z0-9=&-]+)"
_FORM = re.compile(
    rf"{_FORM_NAME} (?:contains|sends|includes|produces|encodes|shows) "
    rf"(?:{_ARTICLE} {_INPUT} as )?{_WIRE}"
)
_SUBMITTED = re.compile(
    rf"(?:When|After) (?:I|we) (?:submit|send|encode) {_FORM_NAME},? "
    rf"{_ARTICLE} {_INPUT} (?:comes out|appears|is encoded|is sent) as {_WIRE}"
)
_TYPES = r"(?:booleans? and nulls?|nulls? and booleans?)"
_TEXT = re.compile(
    rf"(?:[Ww]here|[Hh]ow) (?:do {_TYPES} (?:get|take) (?:their )?(?:text|string) values|"
    rf"are {_TYPES} (?:converted|rendered|turned|mapped) (?:in)?to (?:text|strings?)|"
    rf"does (?:the )?(?:helper|encoder) (?:convert|render) {_TYPES} (?:in)?to (?:text|strings?))"
)
_RESULT = r"(?:them|those values|the result|those strings)"
_REPEAT = re.compile(
    r"(?:[Ww]here|[Hh]ow) does (?:the )?(?:url-?encoded )?form encoder "
    rf"(?:(?:use {_RESULT} to )?(?:repeat|reuse|duplicate) (?:the |a )?(?:same )?(?:field )?key"
    r"(?: (?:for each|for every|per) (?:list )?(?:item|value|element))?|"
    rf"(?:turn|convert|map) {_RESULT} into (?:multiple|several|repeated) "
    r"(?:occurrences|copies) of (?:one|a single|the same) (?:field )?key)"
)
_FILENAME = re.compile(
    r"(?:[Tt]he|[Mm]y|[Oo]ur|[Aa]) multipart (?:upload|request|receiver|part|field) "
    r"(?:gets|sees|has|shows|receives|includes) (?:only |just )?(?:a |the )?"
    r"(?:file ?name|basename)"
)
_PATH = r"(?:has|contains|includes) (?:a path|a directory|directories|a full path)"
_OBJECT = re.compile(
    rf"(?:(?:{_ARTICLE} )?file object(?: {_PATH} in its name|'s name {_PATH})"
    rf"|{_ARTICLE} name (?:on|of) {_ARTICLE} file object {_PATH})"
)
_INFER = re.compile(
    r"(?:[Ww]here|[Hh]ow) is (?:the |a )?(?:file ?name|name|basename) "
    r"(?:inferred|derived|guessed|extracted|determined) from (?:the |that |a )?(?:file )?object"
)
_OWNER = r"(?:multipart )?(?:part|field)"
_PART = re.compile(
    r"(?:[Ww]here|[Hh]ow) (?:does (?:it|that name) become|is (?:it|that name) "
    r"(?:passed|used|set) as) (?:the |a )?"
    rf"(?:{_OWNER}'s file ?name|file ?name (?:of|for) (?:the|that|this) {_OWNER})"
)


def requested(query: str) -> bool:
    """Both questions can fit the form while the report contradicts an operand."""
    pair = paired_locations(query)
    return pair is not None and bool(
        (_TEXT.fullmatch(pair.first) and _REPEAT.fullmatch(pair.second))
        or (_INFER.fullmatch(pair.first) and _PART.fullmatch(pair.second))
    )


def request(pair: LocationPair) -> Field | None:
    if _TEXT.fullmatch(pair.first) and _REPEAT.fullmatch(pair.second):
        if not pair.report:
            return Field.REPEATED
        if form := _FORM.fullmatch(pair.report) or _SUBMITTED.fullmatch(pair.report):
            # Repetition is a property of the wire example, not of a particular key.
            entries = [item.partition("=") for item in form[2].split("&")]
            key = entries[0][0]
            if (
                key
                and form[1] in (None, key + "s", "values", "booleans")
                and all(k == key and eq for k, eq, _ in entries)
                and {v for _, _, v in entries} == {"true", "false", ""}
            ):
                return Field.REPEATED
    if _INFER.fullmatch(pair.first) and _PART.fullmatch(pair.second):
        if not pair.report and "file object" in pair.first and "multipart" in pair.second:
            return Field.FILENAME
        facts = re.split(r",? (?:even though|although|but|while) ", pair.report)
        if (
            len(facts) == 2
            and any(map(_FILENAME.fullmatch, facts))
            and any(map(_OBJECT.fullmatch, facts))
        ):
            return Field.FILENAME
    return None


def _conversion(steps: list[ast.stmt], arg: str) -> bool:
    """Check all three input cases, including a chain of early returns."""
    expected = {True: "true", False: "false", None: ""}
    while expected:
        match steps:
            case [
                ast.If(
                    ast.Compare(ast.Name(name), [ast.Is()], [ast.Constant(value)]),
                    [ast.Return(ast.Constant(str(text)))],
                    rest,
                ),
                *more,
            ] if name == arg and (value is None or type(value) is bool):
                if expected.pop(value, None) != text:
                    return False
                steps = rest + more
            case _:
                return False
    return True


def _name_guard(test: ast.expr, path: str) -> bool:
    match test:
        case ast.Name(name) | ast.Call(
            ast.Name("isinstance"), [ast.Name(name), ast.Name("str" | "basestring")], []
        ):
            return name == path
        case ast.Compare(
            ast.Subscript(ast.Name(name), index), [ast.NotEq()], [ast.Constant(str(char))]
        ):
            return (
                name == path
                and len(char) == 1
                and (
                    isinstance(index, ast.Constant)
                    and type(index.value) is int
                    and index.value == 0
                    or isinstance(index, ast.UnaryOp)
                    and isinstance(index.op, ast.USub)
                    and isinstance(index.operand, ast.Constant)
                    and type(index.operand.value) is int
                    and index.operand.value == 1
                )
            )
    return False


def _basename(steps: list[ast.stmt], arg: str) -> bool:
    if len(steps) not in (1, 2):
        return False
    last = steps[-1]
    path = ""
    if len(steps) == 2:
        path, source = _assigned(steps[0])
        match source:
            case ast.Call(
                ast.Name("getattr"), [ast.Name(obj), ast.Constant("name"), ast.Constant(None)], []
            ) | ast.Attribute(ast.Name(obj), "name") if obj == arg and path:
                pass
            case _:
                return False
        if isinstance(last, ast.If) and len(last.body) == 1 and not last.orelse:
            test = last.test
            tests = (
                test.values
                if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And)
                else [test]
            )
            if not all(_name_guard(t, path) for t in tests):
                return False
            last = last.body[0]
    match last:
        case ast.Return(
            ast.Call(ast.Attribute(ast.Attribute(ast.Name("os"), "path"), "basename"), [value], [])
        ):
            if path:
                return _name(value) == path
            return (
                isinstance(value, ast.Attribute)
                and _name(value.value) == arg
                and value.attr == "name"
            )
    return False


def producer(helper: ast.FunctionDef) -> Field | None:
    steps = _body(helper)
    arg = helper.args.args[0].arg
    if _conversion(steps, arg):
        return Field.REPEATED
    if _basename(steps, arg):
        return Field.FILENAME
    return None


class Encoder(NamedTuple):
    helper: str
    imports: tuple[str, ...] = ()
    guard_types: frozenset[str] = frozenset()


def _sequence(test: ast.expr, value: str) -> bool:
    match test:
        case ast.Call(ast.Name("isinstance"), [ast.Name(name), kinds], []) if name == value:
            types = kinds.elts if isinstance(kinds, ast.Tuple) else [kinds]
            return {"list"} <= set(map(_name, types)) <= {"list", "tuple"}
    return False


def _tuple(expr: ast.expr, key: str, item: str) -> str:
    match expr:
        case ast.Tuple([ast.Name(k), ast.Call(ast.Name(helper), [ast.Name(arg)], [])]) if (
            k == key and arg == item
        ):
            return helper
    return ""


def _expanded(loop: ast.For, fields: str, key: str, value: str) -> str:
    match loop.body:
        case [
            ast.If(
                test,
                [many],
                [ast.Expr(ast.Call(ast.Attribute(ast.Name(out), "append"), [single], []))],
            )
        ] if out == fields and _sequence(test, value):
            helper = _tuple(single, key, value)
        case _:
            return ""
    match many:
        case ast.Expr(ast.Call(ast.Attribute(ast.Name(target), "extend"), [expansion], [])):
            if not isinstance(expansion, (ast.ListComp, ast.GeneratorExp)):
                return ""
            match expansion.generators:
                case [ast.comprehension(ast.Name(item), ast.Name(source), [], 0)]:
                    pair = expansion.elt
                case _:
                    return ""
        case ast.For(
            ast.Name(item),
            ast.Name(source),
            [ast.Expr(ast.Call(ast.Attribute(ast.Name(target), "append"), [pair], []))],
            [],
        ):
            pass
        case _:
            return ""
    if target == fields and source == value and item != key and _tuple(pair, key, item) == helper:
        return helper
    return ""


def _returned(rest: list[ast.stmt], name: str) -> bool:
    if not rest or not isinstance(rest[-1], ast.Return):
        return False
    if not all(isinstance(step, (ast.Assign, ast.AnnAssign)) for step in rest[:-1]):
        return False
    value = rest[-1].value
    outputs = value.elts if isinstance(value, ast.Tuple) else [value]
    return any(
        _name(out) == name
        or isinstance(out, ast.Call)
        and isinstance(out.func, ast.Name)
        and out.func.id[0].isupper()
        and len(out.args) == 1
        and _name(out.args[0]) == name
        and not out.keywords
        for out in outputs
    )


def _form(steps: list[ast.stmt], params: set[str], writes: Mapping[str, int]) -> Encoder | None:
    match steps:
        case [
            setup,
            ast.For(
                ast.Tuple([ast.Name(key), ast.Name(value)]),
                ast.Call(ast.Attribute(ast.Name(source), "items"), [], []),
                _,
                [],
            ) as loop,
            emit,
            *rest,
        ]:
            fields, initial = _assigned(setup)
            if (
                not fields
                or not isinstance(initial, ast.List)
                or initial.elts
                or source not in params
            ):
                return None
            if any(writes.get(n) != 1 for n in (fields, key, value, source)):
                return None
        case _:
            return None
    if not (helper := _expanded(loop, fields, key, value)):
        return None
    if isinstance(emit, ast.Return) and not rest:
        output = emit.value
    else:
        name, output = _assigned(emit)
        if not name or writes.get(name) != 1 or not _returned(rest, name):
            return None
    match output:
        case ast.Call(ast.Attribute(inner, "encode"), [] | [ast.Constant("utf-8")], []):
            output = inner
    match output:
        case ast.Call(
            ast.Name("urlencode"), [ast.Name(data)], [] | [ast.keyword("doseq", ast.Constant(True))]
        ) if data == fields:
            return Encoder(helper)
    return None


def _before_files(
    steps: list[ast.stmt], source: str, fields: str, params: set[str]
) -> tuple[tuple[str, ...], frozenset[str]] | None:
    """Allow input checks, pair conversion and a separate non-file field loop."""
    initialized = False
    normalizers: tuple[str, ...] = ()
    types: set[str] = set()
    other = params - {source}
    for step in steps:
        if isinstance(step, ast.If):
            while isinstance(step, ast.If):
                match step.test, step.body:
                    case (
                        ast.UnaryOp(ast.Not(), ast.Name(name))
                        | ast.Call(
                            ast.Name("isinstance"),
                            [ast.Name(name), ast.Name("str" | "bytes" | "basestring")],
                            [],
                        ),
                        [ast.Raise()],
                    ) if name in params:
                        if isinstance(step.test, ast.Call):
                            types.add(_name(step.test.args[1]))
                    case _:
                        return None
                if not step.orelse:
                    break
                if len(step.orelse) != 1 or not isinstance(step.orelse[0], ast.If):
                    return None
                step = step.orelse[0]
            continue
        if isinstance(step, ast.For):
            if not initialized or _name(step.iter) not in other or step.orelse:
                return None
            for node in ast.walk(step):
                if isinstance(node, (ast.Delete, ast.Return, ast.Raise)) or _name(node) == source:
                    return None
                if (
                    isinstance(node, ast.Attribute)
                    and _name(node.value) == fields
                    and node.attr != "append"
                ):
                    return None
            continue
        name, value = _assigned(step)
        if name == fields and isinstance(value, ast.List) and not value.elts:
            initialized = True
            continue
        match value:
            case ast.Call(
                ast.Name(normalize),
                [ast.BoolOp(ast.Or(), [ast.Name(original), ast.Dict([], [])])],
                [],
            ) if name:
                if original in other and name != source:
                    other.add(name)
                    continue
                if name == original == source and not normalizers:
                    normalizers = (normalize,)
                    continue
        return None
    return (normalizers, frozenset(types)) if initialized else None


def _setup(step: ast.stmt, inputs: set[str]) -> bool:
    """Only skip guards that leave the file-object path open."""
    while isinstance(step, ast.If):
        match step.test, step.body:
            case (
                ast.Call(ast.Name("isinstance" | "hasattr"), [ast.Name(name), _], []),
                [ast.Assign()],
            ) if name in inputs:
                pass
            case ast.Compare(ast.Name(name), [ast.Is()], [ast.Constant(None)]), [
                ast.Continue()
            ] if name in inputs:
                pass
            case _:
                return False
        if not step.orelse:
            return True
        if len(step.orelse) != 1:
            return False
        step = step.orelse[0]
    return isinstance(step, (ast.Assign, ast.AnnAssign))


def _inferred(steps: list[ast.stmt], key: str, value: str) -> tuple[str, str]:
    """On the file-object path, ignore the separate explicit-filename arm."""
    start = 0
    while start < len(steps):
        name, initial = _assigned(steps[start])
        if not isinstance(initial, ast.Constant):
            break
        if name in {key, value}:
            return "", ""
        start += 1
    steps = steps[start:]
    if steps and isinstance(steps[0], ast.If):
        branch = steps[0]
        if not _sequence(branch.test, value) or not branch.orelse:
            return "", ""
        steps = branch.orelse + steps[1:]
    if not steps:
        return "", ""
    result, origin = _assigned(steps[0])
    match origin:
        case ast.BoolOp(ast.Or(), [call, ast.Name(fallback)]) if fallback == key:
            origin = call
    match origin:
        case ast.Call(ast.Name(helper), [ast.Name(obj)], []) if obj == value and result:
            writes = _bindings(ast.Module(steps, []))
            if writes[result] != 1 or writes[key] or writes[value]:
                return "", ""
            # A null check may skip a missing object. It must inspect the
            # same file or an unchanged alias on the inferred-name path.
            aliases = {value}
            for step in steps[1:]:
                if not _setup(step, aliases):
                    return "", ""
                alias, expr = _assigned(step)
                if alias and writes[alias] == 1 and _name(expr) in aliases:
                    aliases.add(alias)
            return helper, result
    return "", ""


def _multipart(loop: ast.For, key: str, value: str) -> tuple[str, str, str]:
    match loop.body:
        case [
            *steps,
            ast.Assign([ast.Name(part)], ast.Call(ast.Name(factory), [], keywords)),
            ast.Expr(ast.Call(ast.Attribute(ast.Name(receiver), "make_multipart"), [], options)),
            ast.Expr(ast.Call(ast.Attribute(ast.Name(fields), "append"), [ast.Name(item)], [])),
        ] if part == receiver == item:
            helper, result = _inferred(steps, key, value)
            args = {arg.arg: _name(arg.value) for arg in keywords}
            if (
                helper
                and args.get("filename") == result
                and args.get("name") == key
                and None not in args
                and all(o.arg not in (None, "name", "filename") for o in options)
                and len(args) == len(keywords)
            ):
                return helper, factory, fields
    return "", "", ""


def _upload(steps: list[ast.stmt], params: set[str], writes: Mapping[str, int]) -> Encoder | None:
    # Check the last loop, then the call that consumes the list of parts.
    match steps:
        case [*prefix, ast.For() as loop, ast.Return(call)]:
            pass
        case [
            *prefix,
            ast.For() as loop,
            ast.Assign([ast.Tuple(names)], call),
            ast.Return(ast.Tuple(outputs)),
        ] if all(map(_name, names)) and list(map(_name, names)) == list(map(_name, outputs)):
            pass
        case _:
            return None
    match loop, call:
        case (
            ast.For(ast.Tuple([ast.Name(key), ast.Name(value)]), source, _, []),
            ast.Call(ast.Name(encode), [ast.Name(arg)], []),
        ) if key != value and "multipart" in encode.split("_"):
            pass
        case _:
            return None
    helper, factory, fields = _multipart(loop, key, value)
    if not helper or fields != arg or writes.get(fields) != 1:
        return None
    match source:
        case ast.Call(ast.Attribute(ast.Name(source_name), "items"), [], []):
            pass
        case ast.Name(source_name):
            pass
        case _:
            return None
    if source_name not in params:
        return None
    setup = _before_files(prefix, source_name, fields, params)
    if setup is None:
        return None
    normalizers, types = setup
    if writes.get(source_name) != 1 + len(normalizers):
        return None
    return Encoder(helper, (factory, encode, *normalizers), types)


def consumer(fn: ast.FunctionDef, field: Field) -> Encoder | None:
    if (
        fn.args.posonlyargs
        or not fn.args.args
        or list(map(_name, fn.decorator_list)) not in ([], ["staticmethod"])
        or not isinstance(fn.body[-1], ast.Return)
    ):
        return None
    steps = _body(fn)
    params = {a.arg for a in fn.args.args}
    writes = _bindings(fn)
    encoder = (_form if field is Field.REPEATED else _upload)(steps, params, writes)
    if not encoder or any(writes[n] for n in (encoder.helper, *encoder.imports)):
        return None
    if any(map(private, (encoder.helper, *writes))) or any(
        isinstance(n, (ast.NamedExpr, ast.Global, ast.Nonlocal)) for n in ast.walk(fn)
    ):
        return None
    return encoder


class Scope(NamedTuple):
    tree: ast.Module
    fn: ast.FunctionDef
    module: Mapping[str, int]
    local: Mapping[str, int]
    redirected: frozenset[str]

    def available(self, name: str, bindings: int = 0) -> bool:
        return (
            not self.local.get(name)
            and self.module.get(name, 0) == bindings
            and name not in self.redirected
        )

    def text_type(self, name: str) -> bool:
        return (name != "basestring" and self.available(name)) or (
            self.available(name, 1) and _ordinary(self.tree, name, 1)
        )


def dependencies(
    field: Field, encoder: Encoder, caller: Scope, helper: Scope, replaced: set[str]
) -> bool:
    """Check the builtins and imports used to recognize both operations."""
    used = {
        n.id for n in ast.walk(caller.fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }
    common = used & {"tuple", "list", "isinstance", "staticmethod", "hasattr", "bytearray"}
    types = encoder.guard_types
    if not replaced.isdisjoint(types) or not all(caller.text_type(n) for n in types):
        return False
    if not all(map(caller.available, common)) or not replaced.isdisjoint(
        {*common, *encoder.imports, encoder.helper}
    ):
        return False
    if field is Field.REPEATED:
        return (
            caller.available("urlencode", 1)
            and "urlencode" not in replaced
            and any(
                isinstance(n, ast.ImportFrom)
                and not n.level
                and n.module == "urllib.parse"
                and any(a.name == "urlencode" and not a.asname for a in n.names)
                for n in caller.tree.body
            )
        )
    names = {_name(n) for n in ast.walk(helper.fn)}
    return (
        helper.available("os", 1)
        and all(map(helper.available, names & {"getattr", "str", "isinstance"}))
        and replaced.isdisjoint(names & {"getattr", "str", "basestring", "isinstance"})
        and (
            "basestring" not in names
            or (helper.available("basestring", 1) and _ordinary(helper.tree, "basestring", 1))
        )
        and replaced.isdisjoint({"os", "path", "basename", "make_multipart"})
        and any(
            isinstance(n, ast.Import) and any(a.name == "os" and not a.asname for a in n.names)
            for n in helper.tree.body
        )
        and all(caller.available(n, 1) and _ordinary(caller.tree, n, 1) for n in encoder.imports)
    )
