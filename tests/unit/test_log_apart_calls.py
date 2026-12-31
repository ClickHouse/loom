"""Every `log_apart` call under `server/` passes a fixed text as `withheld` and a message
whose placeholders match the arguments after it. The signature is `(logger, level,
withheld, msg, *args)`; a call written for `(logger, level, msg, *args)` still
type-checks, since every argument is a `str`, and logs its format string as the fixed
text and an argument as the line. Pure AST: no server module is imported."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_LOG_APART = "log_apart"
_Function = ast.FunctionDef | ast.AsyncFunctionDef


class _Sources:
    """Python sources by path, each parsed once and only where its text holds a name looked
    for: a file that calls or imports a name holds it."""

    def __init__(self, texts: dict[str, str]) -> None:
        self._texts = texts
        self._trees: dict[str, ast.Module] = {}

    def tree(self, path: str) -> ast.Module:
        if path not in self._trees:
            self._trees[path] = ast.parse(self._texts[path], path)
        return self._trees[path]

    def holding(self, name: str) -> Iterator[str]:
        return (path for path, text in self._texts.items() if name in text)


@dataclass(frozen=True)
class _Use:
    """A call of a function by its name, or any other mention of it, and the innermost
    function it sits in."""

    path: str
    node: ast.AST
    function: _Function | None
    called: bool

    @property
    def where(self) -> str:
        return f"{self.path}:{getattr(self.node, 'lineno', 0)}"


def _name_of(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _nodes(tree: ast.Module) -> Iterator[tuple[ast.AST, _Function | None]]:
    """Each node of `tree`, a parent before its children, with the innermost function it
    sits in."""
    todo: list[tuple[ast.AST, _Function | None]] = [(tree, None)]
    while todo:
        node, function = todo.pop()
        yield node, function
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node
        todo.extend((child, function) for child in ast.iter_child_nodes(node))


def _uses(sources: _Sources, name: str) -> Iterator[_Use]:
    """Each call of `name`, bare or as an attribute (`diagnostics.log_apart`), and each
    mention that is not a call: a reference passed on, or an import under another name.
    Through such a mention a call's arguments are out of sight."""
    for path in sources.holding(name):
        called: set[int] = set()
        for node, function in _nodes(sources.tree(path)):
            if isinstance(node, ast.Call) and _name_of(node.func) == name:
                called.add(id(node.func))
                yield _Use(path, node, function, called=True)
            elif _name_of(node) == name and id(node) not in called:
                yield _Use(path, node, function, called=False)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == name and alias.asname not in (None, name):
                        yield _Use(path, node, function, called=False)


def _splats(call: ast.Call) -> bool:
    return any(isinstance(a, ast.Starred) for a in call.args) or any(
        k.arg is None for k in call.keywords
    )


def _takes(msg: str) -> int | None:
    """How many positional arguments `msg` takes as a %-format, by Python's own formatting:
    the one count of zeros it formats with (`%%` takes none, a `*` width one more). None
    where no count does: a mapping key, or a `%` that starts no known conversion."""
    for n in range(msg.count("%") + msg.count("*") + 1):
        try:
            _ = msg % ((0,) * n)
        except TypeError:
            continue
        except ValueError:
            return None
        return n
    return None


def _module_texts(tree: ast.Module) -> dict[str, str]:
    """The module-level names bound to a string constant."""
    texts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name):
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                texts[target.id] = value.value
    return texts


def _withheld(
    sources: _Sources,
    path: str,
    function: _Function | None,
    value: ast.expr,
    seen: set[tuple[str, str]],
) -> list[str]:
    """What is wrong with `value` as a `withheld` text, written at `path` inside `function`.
    It is a string constant with no `%` (it is logged as written, never formatted), a
    module-level name bound to one, or a keyword-only parameter of `function` whose default
    and every value a call passes for it are such texts in their turn."""
    where = f"{path}:{value.lineno}"
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        if "%" in value.value:
            return [f"{where}: withheld {value.value!r} holds a `%`; it is logged unformatted"]
        return []
    if not isinstance(value, ast.Name):
        return [f"{where}: withheld `{ast.unparse(value)}` is not a string constant"]
    name = value.id
    if function is not None:
        stored = {
            n.id
            for n in ast.walk(function)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        if name in stored:
            return [f"{where}: withheld `{name}` is assigned in `{function.name}`"]
        arguments = function.args
        keyword_only = [a.arg for a in arguments.kwonlyargs]
        if name in keyword_only:
            return _forwarded(sources, path, function, name, seen)
        if name in {a.arg for a in [*arguments.posonlyargs, *arguments.args]}:
            return [
                f"{where}: withheld `{name}` is a parameter of `{function.name}` that "
                "a call may pass by position; make it keyword-only"
            ]
    texts = _module_texts(sources.tree(path))
    if name not in texts:
        return [f"{where}: withheld `{name}` is not bound to a string constant in its module"]
    if "%" in texts[name]:
        return [
            f"{where}: withheld `{name}` = {texts[name]!r} holds a `%`; it is logged unformatted"
        ]
    return []


def _forwarded(
    sources: _Sources, path: str, function: _Function, name: str, seen: set[tuple[str, str]]
) -> list[str]:
    """What is wrong with the texts `function` forwards as `withheld` through its
    keyword-only parameter `name`: its default, and the value each call of a function of
    that name under the tree passes for it."""
    if (function.name, name) in seen:
        return []
    seen.add((function.name, name))
    arguments = function.args
    default = arguments.kw_defaults[[a.arg for a in arguments.kwonlyargs].index(name)]
    problems = [] if default is None else _withheld(sources, path, None, default, seen)
    for use in _uses(sources, function.name):
        if not use.called:
            problems.append(
                f"{use.where}: `{function.name}` forwards `{name}` as withheld "
                "and is named other than in a call"
            )
            continue
        assert isinstance(use.node, ast.Call)
        if _splats(use.node):
            problems.append(
                f"{use.where}: a call of `{function.name}` splats its arguments, "
                f"so the `{name}` it forwards as withheld is out of sight"
            )
            continue
        for keyword in use.node.keywords:
            if keyword.arg == name:
                problems += _withheld(sources, use.path, use.function, keyword.value, seen)
    return problems


def _call_problems(sources: _Sources, use: _Use) -> list[str]:
    assert isinstance(use.node, ast.Call)
    call = use.node
    if _splats(call):
        return [f"{use.where}: splats `*args` or `**kwargs`, so its arguments go uncounted"]
    if len(call.args) < 4:
        return [
            f"{use.where}: {len(call.args)} positional argument(s), not the four "
            "(logger, level, withheld, msg)"
        ]
    problems = _withheld(sources, use.path, use.function, call.args[2], set())
    msg, given = call.args[3], len(call.args) - 4
    if not (isinstance(msg, ast.Constant) and isinstance(msg.value, str)):
        problems.append(f"{use.where}: msg `{ast.unparse(msg)}` is not a string constant")
        return problems
    takes = _takes(msg.value)
    if takes is None:
        problems.append(f"{use.where}: msg {msg.value!r} is no %-format of positional arguments")
    elif takes != given:
        problems.append(
            f"{use.where}: msg {msg.value!r} takes {takes} argument(s) and is given {given}"
        )
    return problems


def _census(sources: _Sources) -> tuple[int, list[str]]:
    """How many `log_apart` calls `sources` hold, and what is wrong with any of them."""
    calls, problems = 0, []
    for use in _uses(sources, _LOG_APART):
        if not use.called:
            problems.append(
                f"{use.where}: `log_apart` is named other than in a call, so "
                "its arguments go unchecked"
            )
            continue
        calls += 1
        problems += _call_problems(sources, use)
    return calls, problems


def test_every_log_apart_call_passes_a_fixed_text_and_a_message_its_arguments_fill() -> None:
    """Fails when a `log_apart` call under `server/` passes fewer than four positional
    arguments or splats them, passes as `withheld` anything but a fixed text with no `%`
    (a string constant, a module constant, or a keyword-only parameter whose default and
    every passed value are), or passes as `msg` anything but a string constant whose
    placeholders take exactly the arguments after it, or when `log_apart` is named other
    than in a call. A call written for the old `(logger, level, msg, *args)` fails here:
    its format string, with its `%`, is the `withheld` text."""
    texts = {
        str(path.relative_to(_ROOT)): path.read_text()
        for path in sorted((_ROOT / "server").rglob("*.py"))
    }
    calls, problems = _census(_Sources(texts))
    assert calls, "no `log_apart` call found under server/: the census reads nothing"
    assert not problems, "log_apart calls that log the wrong text:\n" + "\n".join(problems)


_HEAD = "from server.core.diagnostics import log_apart\n"


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        pytest.param(
            'log_apart(log, 30, "the removal failed: %s", str(e))\n',
            "holds a `%`",
            id="old-form-one-argument",
        ),
        pytest.param(
            'log_apart(log, 30, "the removal failed")\n',
            "3 positional argument(s)",
            id="old-form-no-argument",
        ),
        pytest.param(
            'log_apart(log, 30, "%s: %s", op, err)\n',
            "msg `op` is not a string constant",
            id="old-form-two-arguments",
        ),
        pytest.param(
            'log_apart(log, 30, "fixed", "%s: %s", op)\n',
            "takes 2 argument(s) and is given 1",
            id="too-few-arguments",
        ),
        pytest.param(
            'log_apart(log, 30, "fixed", "%(op)s", {"op": op})\n',
            "no %-format",
            id="mapping-key",
        ),
        pytest.param('log_apart(log, 30, "fixed", "%s", *rest)\n', "splats", id="splat"),
        pytest.param(
            'log_apart(log, 30, f"{op} failed", "%s", op)\n',
            "is not a string constant",
            id="formatted-withheld",
        ),
        pytest.param("say = log_apart\n", "named other than in a call", id="not-called"),
        pytest.param(
            "def f(op, *, withheld='left: %s'):\n    log_apart(log, 30, withheld, '%s', op)\n",
            "holds a `%`",
            id="forwarded-default",
        ),
        pytest.param(
            "def f(op, *, withheld='left'):\n"
            "    log_apart(log, 30, withheld, '%s', op)\n"
            "f('x', withheld=op)\n",
            "withheld `op` is not bound",
            id="forwarded-value",
        ),
        pytest.param(
            "def f(op, withheld='left'):\n    log_apart(log, 30, withheld, '%s', op)\n",
            "make it keyword-only",
            id="forwarded-by-position",
        ),
        pytest.param(
            "TEXT = 'left'\n"
            "def f(op, *, withheld=TEXT):\n"
            "    log_apart(log, 30, withheld, '%s took 100%%', op)\n"
            "f('x', withheld=TEXT)\n"
            "diagnostics.log_apart(log, 30, 'fixed', 'line')\n",
            None,
            id="well-formed",
        ),
    ],
)
def test_the_census_names_a_wrong_call_by_its_line(source: str, problem: str | None) -> None:
    """Fails when the census lets through a call written for the old signature, a message
    its arguments do not fill, a splat, a `withheld` text that is not fixed (directly or
    through a forwarding parameter) or a mention of `log_apart` other than a call, names
    the problem without its file and line, or refuses well-formed calls."""
    calls, problems = _census(_Sources({"m.py": _HEAD + source}))
    if problem is None:
        assert calls == 2 and problems == []
    else:
        assert any(problem in p for p in problems), problems
        assert problems and all(p.startswith("m.py:") for p in problems), problems
