"""Trace a changed wrapper default to a check on the returned object."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from enum import Enum
from functools import cache, partial
from itertools import islice
from typing import TYPE_CHECKING, NamedTuple

from loom import file_local_calls
from loom.file_links import Link
from loom.file_lookups import _assigned, _body, _params
from loom.file_passages import _eligible, questions
from loom.file_selection import _locations
from loom.file_subjects import _module_path, _scope, named_import
from loom.file_validators import _bindings, _name, _package

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Terms = Callable[[str], Iterator[bytes]]


class _Runtime(NamedTuple):
    # An empty tuple means unrestricted input. A branch can also retain
    # concrete operands from a short circuit or an earlier assignment.
    choices: tuple[object, ...]
    # Aliases use the same position for the same input. Without a source,
    # the choices can rule out a value but cannot prove a path is open.
    source: object | None = None

    @property
    def live(self) -> bool:
        return not self.choices or self.source is not None

    @property
    def may_be_object(self) -> bool:
        return self.live and (
            not self.choices or any(isinstance(item, _OtherValue) for item in self.choices)
        )

    @property
    def position_source(self) -> object:
        # Without a source, only aliases of this binding share its positions.
        return self.source if self.source is not None else id(self)

    @property
    def receiver_key(self) -> object:
        if not isinstance(self.source, _InputPair):
            return self.source
        # Two expressions can read the same pair but select objects in different positions.
        positions = tuple(
            (index, item)
            for index, item in enumerate(self.choices)
            if isinstance(item, _OtherValue)
        )
        return self.source, positions


class _Field(NamedTuple):
    receiver: object
    name: str


class _Known(dict[str | _Field, object]):
    """Branches and forwarded arguments share receiver identities, but not local writes."""

    def __init__(self, values: Mapping[str | _Field, object], parent: _Known | None = None) -> None:
        super().__init__(values)
        self.receivers: dict[object, object] = parent.receivers if parent is not None else {}

    def copy(self) -> _Known:
        return _Known(self, self)


def _binding(value: ast.expr, known: _Known) -> str | _Field:
    """A field follows the same receiver through aliases and forwarded arguments."""
    if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
        owner = known.get(value.value.id)
        if isinstance(owner, _Runtime) and owner.may_be_object:
            # A pair can refer to the same parent twice. Keep its history out of field keys.
            receiver = known.receivers.setdefault(owner.receiver_key, object())
            return _Field(receiver, value.attr)
    return _name(value)


class _InputPair(NamedTuple):
    """Keep both operands in row-major order when the last can determine identity."""

    first: object
    second: object
    rows: int
    columns: int

    def align(self, value: object, unknown: ast.expr) -> object:
        if self.rows * self.columns > _MAX_INPUT_COMBINATIONS:
            return unknown
        if not isinstance(value, _Runtime) or value.source == self:
            return value
        inputs = value.choices or _IDENTITY_INPUTS
        if value.source == self.first:
            choices = tuple(item for item in inputs for _ in range(self.columns))
        elif value.source == self.second:
            choices = inputs * self.rows
        elif isinstance(value.source, _InputPair):
            if value.source != _InputPair(self.second, self.first, self.columns, self.rows):
                return unknown
            choices = tuple(item for row in range(self.rows) for item in inputs[row :: self.rows])
        else:
            return value
        return _Runtime(choices, self) if len(choices) == self.rows * self.columns else unknown


def _pair(*values: object) -> _InputPair | None:
    for value in values:
        if isinstance(value, _Runtime) and isinstance(value.source, _InputPair):
            return value.source
    return None


class _UnresolvedComparison:
    """A custom comparison can control an exit without identifying either operand."""


class _OtherValue(Enum):
    """A short circuit can return a non-singleton with known truth but unknown equality."""

    FALSEY = False
    TRUTHY = True

    def __bool__(self) -> bool:
        return self is _OtherValue.TRUTHY


_IDENTITY_INPUTS = (None, False, True, _OtherValue.FALSEY, _OtherValue.TRUTHY)
_TRUTH_OUTCOMES = tuple(bool(item) for item in _IDENTITY_INPUTS)
_MAX_BRANCH_OUTCOMES = 8
_MAX_INPUT_COMBINATIONS = _MAX_BRANCH_OUTCOMES**2


class Site(NamedTuple):
    paths: tuple[str, str]
    wrapper: bytes
    direct: bytes
    subject: bytes
    empty: bool


_DEFAULT = re.compile(
    r"(?:which|what) default (?:setting |value )?(?:explains|controls|causes|accounts for) "
    r"(?:this|that|the)(?: (?:difference|behavior|change|contrast))?",
    re.I,
)
_FAILURE = re.compile(
    r"why (?:do|are) (two|multiple|several|empty) (?:[a-z]+ )?([a-z]+) "
    r"(?:fail|rejected|raise an? error)(?: (?:even )?in the ([a-z]+) case)?",
    re.I,
)


def paths(query: str, sites: tuple[Site, ...] | None, terms: _Terms) -> tuple[str, ...] | None:
    if (
        sites is None
        or len(query) > 256
        or "default" not in query.lower()
        or not (parts := questions(query))
    ):
        return None
    report, first, second = parts
    if not _DEFAULT.fullmatch(first) or not (failure := _FAILURE.fullmatch(second)):
        return None
    sides = re.split(r"\b(?:but|whereas|yet)\b", report, flags=re.I)
    if (
        not query.isascii()
        or len(sides) != 2
        or not re.fullmatch(r"[A-Z]?[a-z ,]+", report)
        or not re.search(r"\b(?:accept|allow|check|honou?r|respect|use|support|keep)s?\b", sides[0])
        or not re.search(r"\bdirect(?:ly)?\b", sides[1])
        or re.search(
            r"\b(?:and|or|only|except|instead|never|other|ignore|rejects?|fails?|skips?)\b",
            report,
            re.I,
        )
    ):
        return ()
    left, right = (set(terms(side)) for side in sides)
    subject = set(terms(failure[2])) & (left - right)
    origin = set(terms(failure[3])) if failure[3] else left
    choices = [
        site.paths
        for site in sites
        if site.wrapper in left - right
        and site.direct in right - left
        and site.subject in subject
        and site.empty == (failure[1].lower() == "empty")
        and site.wrapper in origin
    ]
    return _locations(query, choices[0]) if len(choices) == 1 else ()


def _defaults(fn: _Function) -> dict[str, ast.expr]:
    args = fn.args
    pairs = zip(reversed(args.args), reversed(args.defaults), strict=False)
    named = zip(args.kwonlyargs, args.kw_defaults, strict=True)
    return {a.arg: d for a, d in (*pairs, *named) if d}


def _call(value: ast.expr | None) -> ast.Call | None:
    if isinstance(value, ast.Await):
        value = value.value
    return value if isinstance(value, ast.Call) else None


def _bind(fn: _Function, value: ast.expr | None) -> dict[str, ast.expr]:
    """Bind only explicit arguments. A variadic overload cannot establish uniqueness."""
    call = _call(value)
    args = fn.args
    if (
        not call
        or isinstance(value, ast.Await) != isinstance(fn, ast.AsyncFunctionDef)
        or fn.decorator_list
        or args.vararg
        or args.kwarg
        or args.posonlyargs
        or not all(isinstance(a, ast.Name) for a in call.args)
        or any(
            not isinstance(k.value, (ast.Name, ast.Attribute, ast.Constant)) for k in call.keywords
        )
    ):
        return {}
    positional = [a.arg for a in args.args]
    if isinstance(call.func, ast.Attribute):
        if not positional:
            return {}
        # Instance binding consumes the first argument regardless of its name.
        positional.pop(0)
    names = set(positional) | {a.arg for a in args.kwonlyargs}
    bound = dict(zip(positional, call.args, strict=False))
    bound.update({kw.arg: kw.value for kw in call.keywords if kw.arg})
    if len(bound) != len(call.args) + len(call.keywords):
        return {}
    if not bound.keys() <= names <= bound.keys() | _defaults(fn).keys():
        return {}
    return bound


def _compare(left: object, operator: ast.cmpop, right: object) -> bool | None:
    if isinstance(operator, (ast.Eq, ast.NotEq)):
        if isinstance(left, _OtherValue) or isinstance(right, _OtherValue):
            return None
        return (left == right) != isinstance(operator, ast.NotEq)
    if isinstance(operator, (ast.Is, ast.IsNot)) and (
        left is None or right is None or isinstance(left, bool) or isinstance(right, bool)
    ):
        return (left is right) != isinstance(operator, ast.IsNot)
    return None


def _unrestricted(value: object) -> bool:
    return isinstance(value, _Runtime) and not value.choices


def _literal(expr: ast.expr, known: _Known) -> object:
    if isinstance(expr, ast.Constant):
        return expr.value
    value = known.get(_binding(expr, known), expr)
    return expr if _unrestricted(value) else value


def _truth(test: ast.expr, known: _Known, depth: int = 0) -> bool | None:
    """Decide simple tests on literals and comparisons that agree for every choice."""
    if depth > 8:
        return None
    match test:
        case ast.UnaryOp(ast.Not(), operand):
            result = _truth(operand, known, depth + 1)
            return None if result is None else not result
        case ast.BoolOp(op, parts):
            decisive = isinstance(op, ast.Or)
            unknown = False
            for part in parts:
                result = _truth(part, known, depth + 1)
                if result is decisive:
                    return decisive
                unknown |= result is None
            return None if unknown else not decisive

    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = _literal(test.left, known), _literal(test.comparators[0], known)
        if isinstance(left, ast.expr) or isinstance(right, ast.expr):
            return None
        operator = test.ops[0]
        if isinstance(right, _Runtime):
            left, right = right, left
        if isinstance(left, _Runtime):
            if isinstance(right, _Runtime):
                return None
            results = {_compare(choice, operator, right) for choice in left.choices}
            return results.pop() if len(results) == 1 else None
        return _compare(left, operator, right)
    value = _literal(test, known)
    if isinstance(value, _Runtime):
        outcomes = {bool(choice) for choice in value.choices}
        return outcomes.pop() if len(outcomes) == 1 else None
    return None if isinstance(value, ast.expr) else bool(value)


class _ExitReads(NamedTuple):
    fields: set[str]
    names: set[str]
    known: _Known
    assignments: list[tuple[str, ast.expr, tuple[ast.expr, ...]]]
    exits: list[tuple[ast.expr, bool]]

    def include(self, value: ast.expr) -> None:
        for node in ast.walk(value):
            if isinstance(node, ast.Attribute):
                self.fields.add(node.attr)
            elif isinstance(node, ast.Name):
                self.names.add(node.id)

    def trace(self) -> None:
        # Assignments are in reverse order. A later exit can refer to a local alias.
        for name, value, selectors in self.assignments:
            # A self-assignment keeps the same input on both paths.
            if name in self.names and _name(value) != name:
                self.include(value)
                for test in selectors:
                    self.include(test)


def _inputs(value: ast.expr) -> Iterator[str]:
    """Follow the inputs to a conversion, excluding the callable itself."""
    pending: list[ast.AST] = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Call) and node.args:
            pending.extend(node.args)
        else:
            pending.extend(ast.iter_child_nodes(node))


def _exit_inputs(reads: _ExitReads, needed: set[str], multiple: bool) -> set[str] | None:
    # Several tests on an input can contradict one another. Only allow checks
    # on separate operation results when more than one exit is unresolved.
    results: dict[str, bool] = {}
    for test, raises in reads.exits:
        if not multiple:
            needed.update(_inputs(test))
            continue
        if not raises:
            return None
        match test:
            case ast.Compare(ast.Name(name), [ast.Is()], [ast.Constant(None)]):
                missing = True
            case ast.UnaryOp(ast.Not(), ast.Call(ast.Attribute(ast.Name(name), _), [], [])):
                missing = False
            case _:
                return None
        if name in results:
            return None
        results[name] = missing
        needed.add(name)
    bound: set[str] = set()
    for name, value, _ in reads.assignments:
        if name not in needed:
            continue
        if name in results:
            if name in bound:
                return None
            # A lookup can supply a value before its fallback is evaluated.
            if results[name] and isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                value = value.values[0]
            if isinstance(value, ast.Subscript):
                value = value.value
            if not isinstance(value, ast.Call):
                return None
        bound.add(name)
        needed.update(_inputs(value))
    return needed - bound if results.keys() <= bound else None


def _local_exits(
    before: _ExitReads,
    setup: _ExitReads,
    passed: Mapping[str, ast.expr],
    wrapper: _Function,
    direct: _Function,
) -> bool:
    count = len(before.exits) + len(setup.exits)
    if not count:
        return True
    inner = _exit_inputs(setup, set(), count > 1)
    if inner is None or not inner <= {a.arg for a in direct.args.args + direct.args.kwonlyargs}:
        return False
    forwarded = {name for key in inner & passed.keys() for name in _inputs(passed[key])}
    outer = _exit_inputs(before, forwarded, count > 1)
    return (
        outer is not None
        and bool(outer)
        and outer <= {a.arg for a in wrapper.args.args + wrapper.args.kwonlyargs}
    )


def _runtime_read(value: ast.expr, known: _Known, depth: int = 0) -> bool:
    """Limit reads to a name, a field or a simple operation on runtime inputs."""
    if depth > 3:
        return False
    match value:
        case ast.Name() | ast.Attribute(ast.Name(), _):
            key = _binding(value, known)
            if key in known:
                return isinstance(runtime := known[key], _Runtime) and runtime.live
            return isinstance(key, _Field)
        case ast.Call(ast.Attribute(ast.Name(name), _), [], []):
            return isinstance(owner := known.get(name), _Runtime) and owner.may_be_object
        case ast.Call(ast.Name() | ast.Attribute(ast.Name(), _), args, []):
            return bool(args) and all(_runtime_read(arg, known, depth + 1) for arg in args)
        case ast.Subscript(ast.Call() as call, ast.Constant()):
            return _runtime_read(call, known, depth + 1)
    return False


def _input(value: ast.expr, known: _Known) -> _Runtime:
    key = _binding(value, known)
    if isinstance(bound := known.get(key), _Runtime):
        return bound
    return _Runtime((), key if isinstance(key, _Field) else value)


def _condition(value: ast.expr, known: _Known, depth: int = 0) -> _Runtime | None:
    """Preserve the order of outcomes when an alias reverses a test."""
    kind = _runtime_expression(value, known, depth)
    if kind and not kind.choices:
        return _Runtime(_TRUTH_OUTCOMES, kind.source)
    return kind


def _runtime_expression(value: ast.expr, known: _Known, depth: int = 0) -> _Runtime | None:
    """An unresolved exit needs a runtime choice, even through a local assignment."""
    if depth > 8:
        return None
    match value:
        case ast.Name(name) if isinstance(runtime := known.get(name), _Runtime):
            return runtime if runtime.live else None
        case ast.UnaryOp(ast.Not(), operand):
            if test := _condition(operand, known, depth + 1):
                return _Runtime(tuple(not item for item in test.choices), test.source)
            return None
        case ast.Compare(left, [ast.Eq() | ast.NotEq() | ast.Is() | ast.IsNot() as op], [right]):
            if isinstance(left, ast.Constant):
                left, right = right, left
            if not isinstance(right, ast.Constant) or not _runtime_read(left, known):
                return None
            source = _input(left, known)
            inputs = source.choices
            identity = isinstance(op, (ast.Is, ast.IsNot))
            if not inputs and identity and (right.value is None or isinstance(right.value, bool)):
                inputs = _IDENTITY_INPUTS
            if inputs:
                choices = tuple(_compare(item, op, right.value) for item in inputs)
                if None not in choices:
                    return _Runtime(choices, source.source)
            # User-defined equality can return an arbitrary value.
            origin = _UnresolvedComparison() if isinstance(source.source, _InputPair) else value
            return _Runtime((False, True) if identity else (), origin)
        case ast.BoolOp():
            selected = _short_circuit(value, known, depth)
            return selected if isinstance(selected, _Runtime) else None
    return _input(value, known) if _runtime_read(value, known) else None


def _short_circuit(value: ast.BoolOp, known: _Known, depth: int) -> object:
    """Return the selected operand for each supported input combination."""
    if depth > 8:
        return value
    decisive = isinstance(value.op, ast.Or)
    live = None
    for part in value.values:
        operand = _literal(part, known)
        if isinstance(part, ast.BoolOp):
            operand = _short_circuit(part, known, depth + 1)
        elif isinstance(operand, ast.expr):
            result = _truth(part, known)
            operand = (
                result
                if result is not None
                else _runtime_expression(part, known, depth + 1) or part
            )
        if isinstance(operand, ast.expr):
            return value
        if isinstance(operand, _Runtime):
            truths = {bool(item) for item in operand.choices}
            last = part is value.values[-1]
            if not last and truths == {not decisive}:
                continue
            if not operand.live:
                return value
            if live:
                if not last or truths != {not decisive}:
                    return value
                # The first operand determines truth. The last can still supply the value.
                if live.source != operand.source:
                    pair = _pair(live, operand) or _InputPair(
                        live.source,
                        operand.source,
                        len(live.choices or _IDENTITY_INPUTS),
                        len(operand.choices),
                    )
                    first, second = pair.align(live, value), pair.align(operand, value)
                    if (
                        not isinstance(first, _Runtime)
                        or not isinstance(second, _Runtime)
                        or first.source != second.source
                    ):
                        return value
                    live, operand = first, second
                inputs = live.choices or _IDENTITY_INPUTS
                fallback = operand.choices
                if len(inputs) != len(fallback):
                    return value
                return _Runtime(
                    tuple(
                        item if bool(item) is decisive else fallback[i]
                        for i, item in enumerate(inputs)
                    ),
                    live.source,
                )
            if last or truths == {decisive}:
                return operand
            live = operand
        elif bool(operand) is decisive or part is value.values[-1]:
            if not live:
                return operand
            inputs = live.choices or _IDENTITY_INPUTS
            selected = tuple(item if bool(item) is decisive else operand for item in inputs)
            return _Runtime(selected, live.source)
    return value


def _same_value(left: object, right: object) -> bool:
    return left is right or (
        not isinstance(left, _Runtime) and type(left) is type(right) and left == right
    )


def _field_alternative(left: object, right: object, entry: object) -> _Runtime | None:
    """Keep a field paired with a literal or a field test paired with a boolean."""
    if isinstance(right, _Runtime):
        left, right = right, left
    if not isinstance(left, _Runtime) or isinstance(right, (_Runtime, ast.expr)):
        return None
    if not left.choices:
        return left if _same_value(right, entry) else None
    if isinstance(right, bool) and all(isinstance(item, bool) for item in left.choices):
        return left
    return None


def _branch_value(
    left: object,
    right: object,
    entry: object,
    test: ast.expr,
    selector: _Runtime | None,
    joined: dict[tuple[object, object], object],
    *,
    field: bool,
) -> object:
    """Keep a bounded set of branch outcomes, distinguishing literals by type."""
    if _same_value(left, right):
        return left
    if selector and isinstance(selector.source, _UnresolvedComparison):
        return test
    pair = _pair(selector, left, right)
    operand = entry if field else _field_alternative(left, right, entry)
    if (
        selector
        and not pair
        and (field or isinstance(selector.source, _Field))
        and isinstance(operand, _Runtime)
        and isinstance(operand.source, _Field)
        and selector.source != operand.source
    ):
        # A later assignment can test the field that supplied the selected value.
        pair = _InputPair(
            selector.source,
            operand.source,
            len(selector.choices),
            len(operand.choices or _IDENTITY_INPUTS),
        )
    if selector and pair:
        aligned = pair.align(selector, test)
        if not isinstance(aligned, _Runtime):
            return test
        selector = aligned
        left, right = pair.align(left, test), pair.align(right, test)
    shared = selector is not None and all(
        not isinstance(v, _Runtime) or v.source == selector.source for v in (left, right)
    )
    for value in (left, right):
        if (
            selector
            and isinstance(value, _Runtime)
            and value.source == selector.source
            and len(value.choices or _IDENTITY_INPUTS) != len(selector.choices)
        ):
            return test
        if isinstance(value, ast.expr) or not (
            isinstance(value, (_Runtime, bool))
            or _same_value(value, entry)
            or (shared and value is None)
        ):
            return test

    # A test and its aliases choose the same input in the same position.
    if selector and shared:
        choices = []
        for index, truth in enumerate(selector.choices):
            value = left if truth else right
            if isinstance(value, _Runtime):
                value = (value.choices or _IDENTITY_INPUTS)[index]
            choices.append(value)
        if all(_same_value(item, choices[0]) for item in choices):
            return choices[0]
        return _Runtime(tuple(choices), selector.source)

    def retained(value: _Runtime, index: int, selected: bool) -> bool:
        return (
            not selector
            or value.source != selector.source
            or bool(selector.choices[index]) is selected
        )

    if _unrestricted(left) or _unrestricted(right):
        other = right if _unrestricted(left) else left
        if not (isinstance(other, _Runtime) or _same_value(other, entry)):
            return test

        # The two branches can share inputs without returning the same literals.
        def branch(value: object, selected: bool) -> tuple[object, tuple[object, ...]]:
            if isinstance(value, _Runtime):
                inputs = value.choices or _IDENTITY_INPUTS
                kept = tuple(i for i in range(len(inputs)) if retained(value, i, selected))
                return (value.position_source, len(inputs), kept), tuple(inputs[i] for i in kept)
            return None, (value,)

        first, before = branch(left, True)
        second, after = branch(right, False)
        if len(before) + len(after) > _MAX_INPUT_COMBINATIONS:
            return test
        return _Runtime(before + after, joined.setdefault((first, second), object()))

    # Number outcomes in first-use order. Complementary assignments share
    # the same choice positions with opposite values.
    outcomes: dict[tuple[type, object], int] = {}

    def positions(value: object, branch: bool) -> object:
        if not isinstance(value, _Runtime):
            return outcomes.setdefault((type(value), value), len(outcomes))
        indexes = tuple(
            outcomes.setdefault((type(item), item), len(outcomes))
            for i, item in enumerate(value.choices)
            if retained(value, i, branch)
        )
        return value.position_source, indexes

    key = positions(left, True), positions(right, False)
    if len(outcomes) > _MAX_BRANCH_OUTCOMES:
        # Losing track of the options cannot prove an exit is open.
        return test
    values = tuple(item for _, item in outcomes)
    if len(values) == 1:
        return values[0]
    return _Runtime(values, joined.setdefault(key, object()) if selector else None)


def _blocked(body: list[ast.stmt], known: _Known, earlier: _ExitReads, depth: int = 0) -> bool:
    if depth > 8:
        return True
    for step in body:
        if isinstance(step, ast.Raise):
            return True
        match step:
            case ast.Assign([target], value) | ast.AnnAssign(target, _, value):
                name = _binding(target, known)
            case _:
                name, value = "", None
        if name and value:
            if isinstance(value, ast.Constant):
                known[name] = value.value
            elif (bound := _binding(value, known)) in known:
                known[name] = known[bound]
            elif (
                isinstance(value, (ast.Compare, ast.UnaryOp))
                and (result := _truth(value, known)) is not None
            ):
                known[name] = result
            elif isinstance(value, ast.BoolOp):
                selected = _short_circuit(value, known, 0)
                # A lookup may supply a data value before a named fallback is read.
                if (
                    selected is value
                    and isinstance(value.op, ast.Or)
                    and len(value.values) == 2
                    and isinstance(value.values[0], (ast.Call, ast.Subscript))
                    and isinstance(value.values[1], ast.Name)
                    and _runtime_read(value.values[0], known)
                    and (value.values[1].id not in known or _runtime_read(value.values[1], known))
                ):
                    selected = _Runtime((), value)
                known[name] = selected
            else:
                known[name] = _runtime_expression(value, known) or value
        if not isinstance(step, ast.If):
            continue
        choice = _truth(step.test, known)
        if choice is not None:
            if _blocked(step.body if choice else step.orelse, known, earlier, depth + 1):
                return True
            continue
        yes, no = known.copy(), known.copy()
        left = _blocked(step.body, yes, earlier, depth + 1)
        right = _blocked(step.orelse, no, earlier, depth + 1)
        if left and right:
            return True
        if left or right:
            # An earlier exit on the same field could explain the failure.
            earlier.include(step.test)
            if not _runtime_expression(step.test, known):
                return True
            earlier.exits.append((step.test, left))
            known.clear()
            known.update(no if left else yes)
            continue
        selector = _condition(step.test, known)
        joined: dict[tuple[object, object], object] = {}
        for key in yes.keys() | no.keys():
            if isinstance(key, _Field):
                # A branch without a write still reads the incoming field.
                initial = known.get(key, _Runtime((), key))
                yes.setdefault(key, initial)
                no.setdefault(key, initial)
                known[key] = initial
            known[key] = (
                _branch_value(
                    yes[key],
                    no[key],
                    known.get(key, step.test),
                    step.test,
                    selector,
                    joined,
                    field=isinstance(key, _Field),
                )
                if key in yes and key in no
                else step.test
            )
    return False


def _only_field_reads(value: ast.expr, source: str) -> bool:
    """A container or another local could expose the whole input to a later call."""
    return not isinstance(value, ast.Name) and all(
        isinstance(node, ast.Attribute)
        for node in ast.walk(value)
        if any(_name(child) == source for child in ast.iter_child_nodes(node))
    )


def _setup(
    fn: _Function,
    writes: Counter[str],
    values: Mapping[str, object],
    flag: str,
    source: str,
    members: set[str],
    receiver: str = "",
    constructor: ast.Call | None = None,
    method: str = "",
    inherited: _Known | None = None,
) -> _ExitReads | None:
    """Accept local setup and conditional result configuration before the call."""
    # Bound the control flow analysis even if several wrappers share this body.
    reads = methods = 0
    for count, node in enumerate(ast.walk(fn), 1):
        if count > 1024 or isinstance(node, (ast.Yield, ast.YieldFrom, ast.NamedExpr)):
            return None
        reads += _name(node) == flag
        methods += isinstance(node, ast.Attribute) and node.attr == method
    known = _Known(
        {a.arg: values.get(a.arg, _Runtime((), a)) for a in fn.args.args + fn.args.kwonlyargs},
        inherited,
    )
    known.update((key, val) for key, val in (inherited or {}).items() if isinstance(key, _Field))
    earlier = _ExitReads(set(), set(), known, [], [])
    body = _body(fn)[: -2 if receiver else -1]
    if (
        fn.decorator_list
        or fn.args.posonlyargs
        or any(writes[k] != 1 for k, v in values.items() if isinstance(v, bool))
        or (receiver and writes[receiver] != 1)
        or (method and methods != 1)
        or reads != 1
        or _blocked(body, known, earlier)
    ):
        return None
    pending: list[tuple[ast.stmt, tuple[ast.expr, ...]]] = [(step, ()) for step in body]
    top_level = set(body)
    exposed: set[str] = set()
    while pending:
        step, selectors = pending.pop()
        match step:
            case ast.If(test, yes, no):
                pending.extend((child, (*selectors, test)) for child in (*yes, *no))
                value = test
            case ast.Assign([target], value) | ast.AnnAssign(target, _, value):
                if isinstance(target, ast.Attribute) and value and writes[source]:
                    # A later call can change the forwarded input through this attribute.
                    earlier.include(value)
                if isinstance(target, ast.Name) and value:
                    earlier.assignments.append((target.id, value, selectors))
                    if target.id in exposed and isinstance(
                        value, (ast.Name, ast.Attribute, ast.Subscript)
                    ):
                        earlier.include(value)
                while isinstance(target, ast.Attribute):
                    earlier.fields.add(target.attr)
                    target = target.value
                if not isinstance(target, ast.Name):
                    return None
            case ast.Expr(ast.Call(ast.Attribute(obj, _)) as value) if (
                receiver and step not in top_level
            ):
                while isinstance(obj, ast.Attribute):
                    obj = obj.value
                if _name(obj) != receiver:
                    return None
            case ast.Pass() | ast.Raise():
                continue
            case _:
                return None
        if value is None:
            continue
        uses_input = calls = False
        for node in ast.walk(value):
            if isinstance(node, ast.Call) and node is not constructor:
                calls = True
            if isinstance(node, ast.Attribute) and receiver and _name(node.value) == receiver:
                members.add(node.attr)
            if isinstance(node, ast.Name) and node.id == source:
                uses_input = True
        if uses_input and (
            calls or value is not constructor and not _only_field_reads(value, source)
        ):
            return None
        if calls:
            # A call can change its receiver or any argument through a local alias.
            exposed.update(n.id for n in ast.walk(value) if isinstance(n, ast.Name))
    earlier.names.update(exposed if writes[source] else exposed & values.keys())
    return earlier


def _derived(
    value: ast.expr | None, inputs: set[str], writes: Counter[str], depth: int = 0
) -> bool:
    """Follow named conversions with only input-derived arguments."""
    if isinstance(value, ast.Name):
        return value.id in inputs
    return (
        depth < 2
        and isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and not writes[value.func.id]
        and bool(value.args)
        and not value.keywords
        and all(_derived(arg, inputs, writes, depth + 1) for arg in value.args)
    )


def _computed(
    fn: _Function, name: str, writes: Counter[str], inputs: set[str], origins: set[str]
) -> set[str]:
    """A local can supply a measurement when all paths read from forwarded inputs."""

    def measure(step: ast.stmt, live: set[str]) -> str | None:
        key, value = _assigned(step)
        if key != name:
            if key and writes[key] == 1 and _derived(value, live, writes):
                live.add(key)
            return None
        match value:
            case ast.Attribute(ast.Name(obj), field) if obj in inputs:
                return field
            case ast.Attribute(ast.Call(ast.Attribute(ast.Name(obj), _), [], []), field) if (
                obj in live
            ):
                return field
            case _:
                return ""

    remaining = writes[name]
    fields: set[str] = set()
    live = origins.copy()
    for step in fn.body[:-2]:
        if (field := measure(step, live)) is not None:
            remaining -= 1
            fields = {field}
        elif isinstance(step, ast.If):
            branches = []
            for body in (step.body, step.orelse):
                local = live.copy()
                branches.append([f for child in body if (f := measure(child, local)) is not None])
            if all(branches):
                remaining -= sum(map(len, branches))
                fields = {branch[-1] for branch in branches}
    # A one-sided branch or a nested write leaves the value uncertain.
    return set() if remaining or "" in fields else fields


class _Arguments(NamedTuple):
    literals: dict[str, ast.Constant]
    fields: set[str]
    earlier: set[str]
    members: set[str]
    imported: str
    constructed_with_input: bool


def _keyword_literals(
    wrapper: _Function,
    direct: _Function,
    passed: Mapping[str, ast.expr],
    call: ast.Call,
    outer: Counter[str],
    inner: Counter[str],
    exits: set[str],
) -> tuple[dict[str, ast.Constant], set[str]] | None:
    """Carry explicit values and defaults through unchanged parameters."""
    names = {k.arg: k.value.id for k in call.keywords if k.arg and isinstance(k.value, ast.Name)}
    if len(call.keywords) > 16:
        return None
    left, right = _defaults(wrapper), _defaults(direct)
    params = {a.arg for a in wrapper.args.args + wrapper.args.kwonlyargs}
    inputs = {
        name
        for name, arg in passed.items()
        if (source := _name(arg)) in params
        and source not in left
        and outer[source] == inner[name] == 1
    }
    live = {name for name in params - left.keys() if outer[name] == 1}
    for step in wrapper.body[:-1]:
        key, value = _assigned(step)
        if key and outer[key] == 1 and _derived(value, live, outer):
            live.add(key)
    origins = {key for key, arg in passed.items() if inner[key] == 1 and _name(arg) in live}
    obj = _name(passed.get(_name(call.args[0])))
    fields = set()
    for kw in call.keywords:
        if isinstance(kw.value, ast.Attribute):
            if _name(kw.value.value) not in inputs or kw.value.attr in fields:
                return None
            fields.add(kw.value.attr)
    literals = {}
    for key, name in names.items():
        if name not in passed and name not in right:
            measured = _computed(direct, name, inner, inputs, origins)
            if not measured or not measured.isdisjoint(fields):
                return None
            fields.update(measured)
            continue
        if inner[name] != 1:
            return None
        supplied = passed.get(name)
        if isinstance(supplied, ast.Attribute):
            # A direct read from a required input supplies a runtime value.
            # An earlier use could have changed the attribute through an alias.
            source = _name(supplied.value)
            if (
                source not in params
                or source in left
                or outer[source] != 1
                or supplied.attr in fields
                or any(_name(n) == source for step in wrapper.body[:-1] for n in ast.walk(step))
            ):
                return None
            fields.add(supplied.attr)
            continue
        if isinstance(supplied, ast.Name):
            if supplied.id == obj or supplied.id not in params or outer[supplied.id] != 1:
                return None
            if supplied.id not in left:
                if supplied.id in exits:
                    return None
                continue
            supplied = left[supplied.id]
        elif supplied is None:
            supplied = right[name]
        if not isinstance(supplied, ast.Constant):
            return None
        literals[key] = supplied
    return literals, fields


def _forwarded_values(
    passed: Mapping[str, ast.expr],
    known: _Known,
    defaults: Mapping[str, object],
    flag: str,
) -> dict[str, object] | None:
    """Use the values that reach the wrapper's return, including assigned literals."""
    effective = dict(defaults)
    for key, argument in passed.items():
        actual = (
            argument.value
            if isinstance(argument, ast.Constant)
            else known.get(_binding(argument, known), _input(argument, known))
        )
        if (
            key != flag
            and key in defaults
            and (isinstance(actual, bool) or isinstance(defaults[key], bool))
            and actual is not defaults[key]
        ):
            return None
        effective[key] = actual
    return effective


def _constructor_only_alias(
    direct: _Function, passed: Mapping[str, ast.expr], obj: str, source: str, constructor: ast.Call
) -> bool:
    """A second parameter for the checked input may only supply the verified constructor."""
    aliases = {key for key, value in passed.items() if key != obj and _name(value) == source}
    if not aliases:
        return True
    if len(constructor.args) != 1 or aliases != {_name(constructor.args[0])}:
        return False
    return not any(
        _name(node) in aliases and node is not constructor.args[0] for node in ast.walk(direct)
    )


def _guard(wrapper: _Function, direct: _Function) -> tuple[ast.Call, ast.expr, _Arguments] | None:
    match wrapper.body[-1], direct.body[-2:]:
        case ast.Return(forward), [
            ast.If(test, [ast.Expr(invocation)], []),
            ast.Return(ast.Name(receiver)),
        ]:
            pass
        case _:
            return None
    enabled = isinstance(test, ast.Name)
    flag = (
        _name(test.operand)
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
        else _name(test)
    )
    passed = _bind(direct, forward)
    left, right = (
        {k: v.value if isinstance(v, ast.Constant) else v for k, v in _defaults(fn).items()}
        for fn in (wrapper, direct)
    )
    if (
        left.get(flag) is not enabled
        or right.get(flag) is not (not enabled)
        or _name(passed.get(flag)) != flag
    ):
        return None
    outer, inner = _bindings(wrapper), _bindings(direct)
    if (
        outer[direct.name]
        or inner[_name(direct.returns)]
        or any(outer[name] != 1 for arg in passed.values() if (name := _name(arg)) in left)
        or not (call := _call(invocation))
        or not isinstance(call.func, ast.Attribute)
        or _name(call.func.value) != receiver
        or len(call.args) != 1
        or not (obj := _name(call.args[0]))
        or len(call.keywords) < 2
    ):
        return None
    source = _name(passed.get(obj))
    required = {a.arg for a in wrapper.args.args + wrapper.args.kwonlyargs} - left.keys()
    if obj in passed:
        if obj in right or inner[obj] != 1 or source not in required or outer[source] != 1:
            return None
    elif inner[obj] or any(
        _name(node) == obj for step in (*wrapper.body, *direct.body[:-2]) for node in ast.walk(step)
    ):
        return None
    for step in direct.body[:-2]:
        name, expr = _assigned(step)
        if name == receiver and isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute) and inner[_name(expr.func.value)]:
                return None
            members: set[str] = set()
            before = _setup(wrapper, outer, left, flag, source or obj, members)
            if before is None:
                return None
            effective = _forwarded_values(passed, before.known, right, flag)
            if effective is None:
                return None
            setup = _setup(
                direct,
                inner,
                effective,
                flag,
                obj,
                members,
                receiver,
                expr,
                call.func.attr,
                before.known,
            )
            if (
                setup is None
                or not _local_exits(before, setup, passed, wrapper, direct)
                or source
                and not _constructor_only_alias(direct, passed, obj, source, expr)
            ):
                return None
            setup.trace()
            for key in setup.names & passed.keys():
                argument = passed[key]
                if isinstance(before.known.get(_name(argument)), ast.expr):
                    return None
                before.include(argument)
            before.trace()
            arguments = _keyword_literals(wrapper, direct, passed, call, outer, inner, before.names)
            if arguments:
                # An attribute or a local can alias the collection itself. Only
                # pass a required argument directly to an input-taking constructor.
                receives_input = bool(source and (expr.args or expr.keywords))
                if receives_input:
                    if len(expr.args) != 1 or expr.keywords:
                        return None
                    arg = _name(expr.args[0])
                    origin = _name(passed.get(arg))
                    if origin not in required or inner[arg] != 1 or outer[origin] != 1:
                        return None
                return (
                    expr,
                    invocation,
                    _Arguments(
                        *arguments,
                        before.fields | setup.fields,
                        members,
                        "" if source else obj,
                        receives_input,
                    ),
                )
    return None


def _unique(scope: ast.Module | ast.ClassDef, *names: str) -> bool:
    bound = _bindings(scope, namespace_only=True)
    return (
        not bound["*"]
        and all(bound[n] == 1 for n in names)
        and _scope(scope).redirected.isdisjoint(names)
    )


def _imports(trees: Mapping[str, ast.Module], path: str, owner: _Declaration) -> bool:
    tree, name = trees[path], owner.name
    if not _unique(tree, name):
        return False
    if named_import(tree, path, owner.path, name, trees.keys()):
        return True
    # A package may re-export the class from a sibling.
    init = _package(owner.path)
    return (
        init in trees
        and _unique(trees[init], name)
        and named_import(trees[init], init, owner.path, name, trees.keys())
        and any(
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module
            and path.rpartition("/")[0] + "/" + node.module.replace(".", "/") + "/__init__.py"
            == init
            and any(a.name == name and not a.asname for a in node.names)
            for node in tree.body
        )
    )


def _initializer_fields(cls: ast.ClassDef, call: ast.Call, module: ast.Module) -> set[str] | None:
    """Only plain initializers can take the input without sending it to unknown code."""
    names = _bindings(cls, namespace_only=True)
    if cls.bases and (
        len(cls.bases) != 1 or _name(cls.bases[0]) != "object" or _bindings(module)["object"]
    ):
        return None
    if cls.keywords or cls.decorator_list or names["__new__"] or names["__setattr__"]:
        return None
    fields: set[str] = set()
    if not names["__init__"]:
        return None if call.args or call.keywords else fields
    if (
        names["__init__"] != 1
        or call.keywords
        or any(isinstance(arg, ast.Starred) for arg in call.args)
    ):
        return None
    for fn in cls.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != "__init__":
            continue
        params = _params(fn)
        # The new instance supplies the first positional argument.
        if not len(params) - len(fn.args.defaults) <= len(call.args) + 1 <= len(params):
            return None
        targets = {params[0]}
        targets.update(
            name
            for name, arg in zip(params[1:], call.args, strict=False)
            if isinstance(arg, ast.Name)
        )
        for step in _body(fn):
            match step:
                case ast.Pass():
                    continue
                case ast.Assign(
                    [ast.Attribute(ast.Name(target), attr)],
                    ast.Constant() | ast.List([]) | ast.Dict([], []) | ast.Tuple([]),
                ) if target in targets:
                    if target != params[0]:
                        fields.add(attr)
                case _:
                    return None
        return fields
    return None


def _constructor_name(func: ast.expr) -> tuple[str, str]:
    if isinstance(func, ast.Attribute):
        return _name(func.value), func.attr
    return _name(func), ""


def _constructed(
    trees: Mapping[str, ast.Module], path: str, owner: _Declaration, receiver: str, attr: str
) -> bool:
    if not attr:
        return receiver == owner.name
    if not receiver:
        return False
    # A configurable factory needs an unambiguous class default as well as the annotation.
    if any(_bindings(tree)[attr] or attr in _scope(tree).redirected for tree in trees.values()):
        return False
    providers = [
        (path, cls)
        for path, tree in trees.items()
        for cls in file_local_calls._visible_items(tree)
        if isinstance(cls, ast.ClassDef) and _bindings(cls, namespace_only=True)[attr]
    ]
    if len(providers) != 1:
        return False
    origin, cls = providers[0]
    return (
        _eligible(origin)
        and cls in trees[origin].body
        and any(
            name == attr and _name(value) == owner.name
            for step in cls.body
            for name, value in [_assigned(step)]
        )
        and _unique(cls, attr)
        and _imports(trees, origin, owner)
        and _imported_input(trees, path, receiver, providers[0])
    )


def _imported_input(
    trees: Mapping[str, ast.Module],
    path: str,
    name: str,
    provider: tuple[str, ast.ClassDef] | None = None,
) -> bool:
    """A runtime object can also come from a unique sibling module binding."""
    tree = trees[path]
    if not _unique(tree, name):
        return False
    for node in tree.body:
        if (
            not isinstance(node, ast.ImportFrom)
            or node.level != 1
            or not node.module
            or not node.module.isidentifier()
            or not any(a.name == name and not a.asname for a in node.names)
        ):
            continue
        target = path.rpartition("/")[0] + "/" + node.module + ".py"
        sibling = trees.get(target)
        if not _eligible(target) or not named_import(tree, path, target, name, trees.keys()):
            return False
        if not sibling:
            # Only a factory with an independently verified class default can be external.
            return provider is not None
        for step in sibling.body:
            key, value = _assigned(step)
            if key == name and isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                factory = value.func.id
                if not _unique(sibling, name, factory):
                    return False
                if provider:
                    # A visible local instance must use the default or inherit it directly.
                    origin, default = provider
                    for cls in sibling.body:
                        if (
                            isinstance(cls, ast.ClassDef)
                            and cls.name == factory
                            and cls is not default
                        ):
                            if len(cls.bases) != 1 or _name(cls.bases[0]) != default.name:
                                return False
                            factory = default.name
                            if not _unique(sibling, factory):
                                return False
                            break
                    if factory == default.name:
                        return target == origin or named_import(
                            sibling, target, origin, factory, trees.keys()
                        )
                return any(
                    isinstance(item, ast.ImportFrom)
                    and not item.level
                    and any(a.name == factory and not a.asname for a in item.names)
                    for item in sibling.body
                )
    return False


def _rejection(
    fn: _Function, inputs: set[str], keywords: Mapping[str, ast.expr], guard: str
) -> tuple[str, bool, set[str], ast.Call | None] | None:
    """A check must reject the collection supplied to the guarded call."""
    if _bindings(fn)["len"] or not inputs:
        return None
    objects = dict.fromkeys(inputs, "")
    fields = {guard}
    predicates: set[tuple[str, str]] = set()

    def overlaps(parent: str, field: str) -> bool:
        # An earlier predicate can exclude the case this check must reject.
        # A child object's presence and its individual fields are separate tests.
        path = parent, field
        if (parent or field) == guard or path in predicates:
            return True
        predicates.add(path)
        fields.update(path)
        return False

    values: dict[str, ast.expr] = {
        name: d for name, d in _defaults(fn).items() if isinstance(d, ast.Constant)
    }
    values.update(keywords)
    checked: set[str] = set()
    precondition: ast.Call | None = None
    for step in _body(fn):
        match step:
            case ast.Assign([ast.Name(alias)], ast.Attribute(ast.Name(source), attr)) if (
                source in inputs and alias not in objects and alias not in keywords
            ):
                objects[alias] = attr
                continue
            case ast.If(condition, [ast.Return() | ast.Raise() as action], []):
                pass
            case _:
                return None
        tests = (
            condition.values
            if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.Or)
            else [condition]
        )
        rejected: tuple[str, bool] | None = None
        for test in tests:
            match test:
                case (
                    ast.UnaryOp(ast.Not(), ast.Name(key))
                    | ast.Compare(ast.Name(key), [ast.Is()], [ast.Constant(None)])
                    | ast.Compare(ast.Name(key), [ast.Eq()], [ast.Constant(0)])
                ):
                    if key in objects:
                        if objects[key] and overlaps("", objects[key]):
                            return None
                        continue
                    value = values.get(key)
                    if value is None:
                        return None
                    zero = isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.Eq)
                    if isinstance(value, ast.Constant) and (
                        (zero and value.value == 0)
                        or (not zero and value.value is None)
                        or (isinstance(test, ast.UnaryOp) and not value.value)
                    ):
                        return None
                    if isinstance(action, ast.Return) and not zero:
                        checked.add(key)
                case ast.UnaryOp(
                    ast.Not(), ast.Call(ast.Attribute(), [ast.Name(arg)], []) as call
                ) if precondition is None and arg in inputs:
                    precondition = call
                case ast.Compare(
                    ast.Attribute(ast.Name(obj), attr), [ast.NotEq()], [ast.Constant()]
                ) if obj in objects:
                    if overlaps(objects[obj], attr):
                        return None
                case ast.Compare(
                    ast.Call(ast.Name("len"), [ast.Attribute(ast.Name(obj), field)], []),
                    [op],
                    [ast.Constant(count)],
                ) if (
                    obj in objects
                    and type(count) is int
                    and isinstance(action, ast.Raise)
                    and keywords.keys() <= checked
                    and rejected is None
                ):
                    if overlaps(objects[obj], field):
                        return None
                    if (isinstance(op, ast.Gt) and count == 1) or (
                        isinstance(op, ast.GtE) and count == 2
                    ):
                        rejected = field, False
                    elif isinstance(op, ast.Eq) and count == 0:
                        rejected = field, True
                    else:
                        return None
                case _:
                    return None
        if rejected:
            fields.discard("")
            return *rejected, fields, precondition
    return None


def _declared(row: _Declaration, node: _Function | ast.ClassDef, owner: str = "") -> bool:
    prefix = owner or row.path[:-3].replace("/", ".")
    return (
        row.qualified == prefix + "::" + node.name
        and row.tier == "treesitter"
        and (row.start, row.end) == (node.lineno, node.end_lineno)
    )


def _resolve(
    catalog: FileCatalog,
    trees: Mapping[str, ast.Module],
    value: ast.expr | None,
    receiver: str = "",
) -> tuple[_Declaration, ast.ClassDef, _Function, dict[str, ast.expr]] | None:
    call = _call(value)
    if (
        not call
        or not isinstance(call.func, ast.Attribute)
        or (receiver and _name(call.func.value) != receiver)
    ):
        return None
    name = call.func.attr
    rows = catalog._owners.get(name, ())
    if not 1 <= len(rows) <= 16:
        return None
    matches = []
    seen = 0
    for path in {r.path for r in rows}:
        for cls in trees[path].body:
            if not isinstance(cls, ast.ClassDef):
                continue
            prefix = path[:-3].replace("/", ".") + "::" + cls.name
            for fn in cls.body:
                if not isinstance(fn, _Function) or fn.name != name:
                    continue
                seen += 1
                if fn.args.kwarg or fn.decorator_list or fn.args.vararg or fn.args.posonlyargs:
                    return None
                found = [r for r in rows if r.path == path and _declared(r, fn, prefix)]
                if len(found) != 1 or found[0].kind not in ("method", "function"):
                    return None
                if bound := _bind(fn, value):
                    matches.append((found[0], cls, fn, bound))
    if seen != len(rows) or len(matches) != 1:
        return None
    _, owner, selected, _ = matches[0]
    # Calling a generator does not run its checks.
    if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(selected)):
        return None
    return matches[0] if _unique(owner, name) else None


def _converted(
    catalog: FileCatalog,
    trees: Mapping[str, ast.Module],
    path: str,
    method: _Function,
    name: str,
    argument: ast.expr,
) -> ast.Constant | None:
    """Follow a local converter only when its first branch returns a known literal."""
    rows = catalog._owners.get(name, ())
    tree = trees[path]
    if (
        not isinstance(argument, ast.Constant)
        or len(rows) != 1
        or rows[0].path != path
        or not file_local_calls._top_level(rows[0])
        or not _unique(tree, name)
        or _bindings(method)[name]
    ):
        return None
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != name or not _declared(rows[0], fn):
            continue
        match _body(fn):
            case [
                ast.If(
                    ast.Compare(ast.Name(key), [ast.Is()], [ast.Constant(expected)]),
                    [ast.Return(ast.Constant() as result)],
                ),
                *_,
            ] if (
                _params(fn) == (key,)
                and (isinstance(expected, bool) or expected is None)
                and argument.value is expected
                and not any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn))
            ):
                return result
    return None


def _precondition(fn: _Function) -> set[str]:
    """Require a path through independent field tests without executing an opaque call."""
    body = _body(fn)
    if len(body) != 1 or not isinstance(body[0], ast.Return) or not body[0].value:
        return set()
    value = body[0].value
    terms = (
        value.values if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.And) else [value]
    )
    if len(terms) > 8:
        return set()
    seen: set[tuple[str, str]] = set()
    for term in terms:
        # The first successful operand of an OR skips every remaining operand.
        if isinstance(term, ast.BoolOp) and isinstance(term.op, ast.Or):
            term = term.values[0]
        match term:
            case ast.Attribute(ast.Name(obj), field):
                key = ""
            case ast.Compare(
                ast.Constant(str(key)),
                [ast.In() | ast.NotIn()],
                [ast.Attribute(ast.Name(obj), field)],
            ):
                pass
            case _:
                return set()
        if obj != fn.args.args[1].arg or (field, key) in seen:
            return set()
        seen.add((field, key))
    return {field for field, _ in seen}


def _delegate(
    catalog: FileCatalog,
    trees: Mapping[str, ast.Module],
    path: str,
    method: _Function,
    params: frozenset[str],
    items: tuple[tuple[str, ast.expr], ...],
) -> tuple[_Declaration, str, bool, set[str], set[str]] | None:
    keywords = dict(items)
    inputs = set(params.difference(keywords))
    body = _body(method)
    guard = ""
    if body and isinstance(body[0], ast.If):
        match body[0].test:
            case ast.Attribute() as subject:
                pass
            case ast.Compare(
                ast.Attribute() as subject, [ast.Eq() | ast.NotEq()], [ast.Constant()]
            ):
                pass
            case ast.Compare(
                ast.Attribute() as subject,
                [ast.In()],
                [ast.Set(choices) | ast.Tuple(choices) | ast.List(choices)],
            ) if choices and all(isinstance(item, ast.Constant) for item in choices):
                pass
            case _:
                return None
        if body[0].orelse or _name(subject.value) not in inputs:
            return None
        guard = subject.attr
        body = body[0].body
    helper = ""
    for step in body:
        name, value = _assigned(step)
        if isinstance(step, (ast.Expr, ast.Return)):
            value = step.value
        match value:
            case ast.Call(ast.Name(function), [ast.Name(arg)], []) if (
                name == arg and name in keywords
            ):
                if helper or not (
                    result := _converted(catalog, trees, path, method, function, keywords[name])
                ):
                    return None
                helper = function
                keywords[name] = result
                continue
        resolved = _resolve(catalog, trees, value, method.args.args[0].arg)
        if not resolved:
            return None
        row, cls, fn, bound = resolved
        if (
            method not in cls.body
            or set(bound) != params
            or any(k != _name(v) for k, v in bound.items())
        ):
            return None
        rejection = _rejection(fn, inputs, keywords, guard)
        if not rejection:
            return None
        subject_field, empty, fields, check = rejection
        helpers = {helper} if helper else set()
        if check:
            target = _resolve(catalog, trees, check, fn.args.args[0].arg)
            if not target or target[1] is not cls:
                return None
            reads = _precondition(target[2])
            if not reads or not reads.isdisjoint(fields):
                return None
            fields.update(reads)
            helpers.add(target[0].name)
        return row, subject_field, empty, fields, helpers
    return None


def _routes(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> Iterator[tuple[_Declaration, _Declaration, _Declaration, _Function, _Function]]:
    functions = {
        row.name: row
        for rows in catalog._owners.values()
        if len(rows) == 1
        for row in rows
        if file_local_calls._top_level(row)
        and re.fullmatch(r"[a-z]+(?:_[a-z]+)+", row.name)
        and _eligible(row.path)
    }
    families = Counter((r.path, r.name.partition("_")[0]) for r in functions.values())
    paths = {path for (path, _), count in families.items() if count > 1}
    if len(paths) > 64:
        return
    for path in paths:
        tree = file_local_calls.source_tree(path, sources, trees)
        nodes = {n.name: n for n in tree.body if isinstance(n, _Function)}
        for wrapper in nodes.values():
            outer = functions.get(wrapper.name)
            if not outer or outer.path != path or not isinstance(wrapper.body[-1], ast.Return):
                continue
            call = _call(wrapper.body[-1].value)
            if not call or not (inner := functions.get(_name(call.func))) or inner.path != path:
                continue
            direct = nodes.get(inner.name)
            if not direct or outer.name.partition("_")[0] != inner.name.partition("_")[0]:
                continue
            target = _name(wrapper.returns)
            owners = catalog._owners.get(target, ())
            if (
                len(owners) == 1
                and owners[0].kind == "class"
                and owners[0].path != path
                and _eligible(owners[0].path)
                and _name(direct.returns) == target
                and _declared(outer, wrapper)
                and _declared(inner, direct)
            ):
                yield outer, inner, owners[0], wrapper, direct


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    terms: _Terms,
    scope: file_local_calls.MethodScope | None,
) -> tuple[Site, ...] | None:
    if not sources or catalog.path_prefix:
        return None
    if sum(m.size_bytes or 0 for m in catalog._modules) > 1024 * 1024:
        return ()
    try:
        # Failed wrappers can all lead to the same large body. Bound attempts
        # before walking either function, and discard an incomplete search.
        pairs = list(islice(_routes(catalog, sources, trees), 17))
        if not 1 <= len(pairs) <= 16 or sum(map(len, sources.values())) > 1024 * 1024:
            return ()
        routes = [
            (outer, inner, owner, *route)
            for outer, inner, owner, wrapper, direct in pairs
            if (route := _guard(wrapper, direct))
            and _unique(trees[outer.path], outer.name, inner.name)
        ]
        if not routes:
            return ()
        for path in sources:
            file_local_calls.source_tree(path, sources, trees)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return ()
    # Share factory resolution by name. Keep each call's arguments separate.
    construction_check = cache(partial(_constructed, trees))
    initializer_fields = cache(_initializer_fields)
    delegate_check = cache(partial(_delegate, catalog, trees))
    pending = []
    paths = set(sources)
    for outer, inner, owner, constructor, value, arguments in routes:
        call = _call(value)
        if not call or not (resolved := _resolve(catalog, trees, value)):
            continue
        row, cls, method, bound = resolved
        bound.update(arguments.literals)
        items = tuple((k.arg, bound[k.arg]) for k in call.keywords if k.arg)
        if (
            row.path != owner.path
            or not _declared(owner, cls)
            or not _module_path(outer.path, paths)
            or not _module_path(owner.path, paths)
            or any(
                edge.kind == "calls"
                and edge.caller == inner
                and edge.target.name == row.name
                and edge.target != row
                for edge in catalog._links
            )
            or not _unique(trees[owner.path], cls.name)
            or _bindings(trees[owner.path]).keys() & {"len", "__init__", "__new__"}
            or not _imports(trees, outer.path, owner)
            or not construction_check(outer.path, owner, *_constructor_name(constructor.func))
            or arguments.imported
            and not _imported_input(trees, inner.path, arguments.imported)
            or not (rejection := delegate_check(row.path, method, frozenset(bound), items))
        ):
            continue
        delegate, subject, empty, fields, helpers = rejection
        if not arguments.members.isdisjoint({row.name, delegate.name, *helpers}):
            continue
        # A keyword copied from a guard or the collection can rule out the failure.
        if not arguments.fields.isdisjoint(fields) or not arguments.earlier.isdisjoint(
            fields | arguments.fields | {row.name, delegate.name}
        ):
            continue
        words = tuple(terms(subject))
        if len(words) == 1 and any(
            kw.arg
            and words[0] in terms(kw.arg)
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
            for kw in call.keywords
        ):
            wrapper, direct = (tuple(terms(row.name))[-1] for row in (outer, inner))
            if len({wrapper, direct, words[0]}) == 3:
                site = Site((outer.path, owner.path), wrapper, direct, words[0], empty)
                bindings = {owner.name, *helpers}
                if arguments.imported:
                    bindings.add(arguments.imported)
                if isinstance(constructor.func, ast.Attribute):
                    bindings.update((_name(constructor.func.value), constructor.func.attr))
                watched_fields = (
                    arguments.fields | fields
                    if arguments.constructed_with_input
                    else arguments.fields
                )
                if (
                    arguments.constructed_with_input
                    or not cls.bases
                    or isinstance(constructor.func, ast.Name)
                    or not (constructor.args or constructor.keywords)
                ):
                    writes = initializer_fields(cls, constructor, trees[owner.path])
                    if writes is None or not watched_fields.isdisjoint(writes):
                        continue
                pending.append((site, (outer, inner, row, delegate), bindings, watched_fields))
    if not pending:
        return ()
    # Only check for replacements once the whole chain is known.
    if scope is None:
        watched = frozenset(row.name for _, chain, _, _ in pending for row in chain).union(
            *(bindings | fields for _, _, bindings, fields in pending)
        )
        scope = file_local_calls.method_scope(sources, trees, watched=watched)
        if scope is None:
            return ()
    # A factory instance can replace its class default in an initializer.
    written = {field.rpartition("::")[2] for fields in scope.packages.values() for field in fields}
    return tuple(
        site
        for site, (outer, inner, row, delegate), bindings, fields in pending
        if bindings.isdisjoint(written)
        and fields.isdisjoint(scope.packages[_package(inner.path)])
        and fields.isdisjoint(scope.packages[_package(row.path)])
        and not scope.replaced(Link(outer, inner, "calls"))
        and all(
            not scope.hidden(target) and not scope.replaced(Link(inner, target, "calls"))
            for target in (row, delegate)
        )
    )
