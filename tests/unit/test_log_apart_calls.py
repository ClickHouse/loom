"""Every `log_apart` call under `server/` passes a fixed text as `withheld` and a message
whose placeholders match the arguments after it. The signature is `(logger, level,
withheld, msg, *args)`; a call written for `(logger, level, msg, *args)` still
type-checks when the arguments it shifts are `str`, and logs its format string as the
fixed text and an argument as the line. Pure AST: no server module is imported."""

from __future__ import annotations

import ast
from collections import Counter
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
        self._texts_by_path: dict[str, dict[str, str]] = {}

    def tree(self, path: str) -> ast.Module:
        if path not in self._trees:
            self._trees[path] = ast.parse(self._texts[path], path)
        return self._trees[path]

    def holding(self, name: str) -> Iterator[str]:
        return (path for path, text in self._texts.items() if name in text)

    def constants(self, path: str) -> dict[str, str]:
        if path not in self._texts_by_path:
            self._texts_by_path[path] = _constants(self.tree(path))
        return self._texts_by_path[path]


@dataclass(frozen=True)
class _Use:
    """A call of a function by its name, or any other mention of it, and the innermost
    function it sits in."""

    path: str
    node: ast.expr | ast.stmt
    function: _Function | None
    called: bool

    @property
    def where(self) -> str:
        return f"{self.path}:{self.node.lineno}"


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
        if isinstance(node, _Function):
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
            elif isinstance(node, ast.Name | ast.Attribute) and _name_of(node) == name:
                if id(node) not in called:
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
    where no count does: a mapping key, or a `%` that starts no known conversion. Logging
    formats a message only when it is given arguments (`LogRecord.getMessage`)."""
    for n in range(msg.count("%") + msg.count("*") + 1):
        try:
            _ = msg % ((0,) * n)
        except TypeError:
            continue
        except ValueError:
            return None
        return n
    return None


def _bound(node: ast.AST) -> str | None:
    """The name `node` binds, if it binds one."""
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, _Function | ast.ClassDef):
        return node.name
    if isinstance(node, ast.alias):
        return (node.asname or node.name).partition(".")[0]
    if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
        return node.name
    return None


def _constants(tree: ast.Module) -> dict[str, str]:
    """The names `tree` binds once, at its top level, to a string constant. A name bound
    anywhere else in the module too (rebound, deleted, or shadowed by a local, a parameter,
    a lambda's parameter or an import) is left out: the text it holds at a call is not
    known from the source."""
    bindings = Counter(name for node in ast.walk(tree) if (name := _bound(node)))
    texts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and bindings[target.id] == 1:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                texts[target.id] = value.value
    return texts


def _withheld(
    sources: _Sources,
    path: str,
    function: _Function | None,
    value: ast.expr,
    seen: set[tuple[str, int, str]],
) -> list[str]:
    """What is wrong with `value` as a `withheld` text, written at `path` inside `function`.
    It is a string constant with no `%` (it is logged as written, never formatted), a name
    its module binds once, at its top level, to such a constant (`_constants`), or a
    keyword-only parameter of `function`, bound nowhere else in it (`_bound`), whose default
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
        bound = Counter(n for node in ast.walk(function) if (n := _bound(node)))
        if name in bound:
            arguments = function.args
            if bound[name] == 1 and name in [a.arg for a in arguments.kwonlyargs]:
                return _forwarded(sources, path, function, name, seen)
            if bound[name] == 1 and name in [
                a.arg for a in [*arguments.posonlyargs, *arguments.args]
            ]:
                return [
                    f"{where}: withheld `{name}` is a parameter of `{function.name}` that "
                    "a call may pass by position; make it keyword-only"
                ]
            return [f"{where}: withheld `{name}` is assigned in `{function.name}`"]
    texts = sources.constants(path)
    if name not in texts:
        return [
            f"{where}: withheld `{name}` is no name its module binds once, to a string constant"
        ]
    if "%" in texts[name]:
        return [
            f"{where}: withheld `{name}` = {texts[name]!r} holds a `%`; it is logged unformatted"
        ]
    return []


def _forwarded(
    sources: _Sources,
    path: str,
    function: _Function,
    name: str,
    seen: set[tuple[str, int, str]],
) -> list[str]:
    """What is wrong with the texts `function` forwards as `withheld` through its
    keyword-only parameter `name`: its default, and the value each call of a function of
    that name under the tree passes for it. Each function is judged once, by where it is
    defined: another of the same name, such as a wrapper that forwards to it, is judged
    too."""
    if (path, function.lineno, name) in seen:
        return []
    seen.add((path, function.lineno, name))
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


def _call_problems(sources: _Sources, use: _Use, seen: set[tuple[str, int, str]]) -> list[str]:
    assert isinstance(use.node, ast.Call)
    call = use.node
    if _splats(call):
        return [f"{use.where}: splats `*args` or `**kwargs`, so its arguments go uncounted"]
    if len(call.args) < 4:
        return [
            f"{use.where}: {len(call.args)} positional argument(s), not the four "
            "(logger, level, withheld, msg)"
        ]
    problems = _withheld(sources, use.path, use.function, call.args[2], seen)
    msg, given = call.args[3], len(call.args) - 4
    if not (isinstance(msg, ast.Constant) and isinstance(msg.value, str)):
        problems.append(f"{use.where}: msg `{ast.unparse(msg)}` is not a string constant")
        return problems
    if given == 0:
        if "%" in msg.value:
            problems.append(
                f"{use.where}: msg {msg.value!r} is given no argument, so it is logged "
                "unformatted, and holds a `%`"
            )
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
    seen: set[tuple[str, int, str]] = set()
    for use in _uses(sources, _LOG_APART):
        if not use.called:
            problems.append(
                f"{use.where}: `log_apart` is named other than in a call, so "
                "its arguments go unchecked"
            )
            continue
        calls += 1
        problems += _call_problems(sources, use, seen)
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
_FORWARDER = "def f(op, *, withheld='left'):\n    log_apart(log, 30, withheld, '%s', op)\n"


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        pytest.param(
            'log_apart(log, 30, "the removal failed: %s", str(e))\n',
            "m.py:2: withheld 'the removal failed: %s' holds a `%`",
            id="old-form-one-argument",
        ),
        pytest.param(
            'log_apart(log, 30, "the removal failed")\n',
            "m.py:2: 3 positional argument(s)",
            id="old-form-no-argument",
        ),
        pytest.param(
            'log_apart(log, 30, "%s: %s", op, err)\n',
            "m.py:2: msg `op` is not a string constant",
            id="old-form-two-arguments",
        ),
        pytest.param(
            'log_apart(log, 30, "fixed", "%s: %s", op)\n',
            "m.py:2: msg '%s: %s' takes 2 argument(s) and is given 1",
            id="too-few-arguments",
        ),
        pytest.param(
            'log_apart(log, 30, "fixed", "%(op)s", {"op": op})\n',
            "m.py:2: msg '%(op)s' is no %-format",
            id="mapping-key",
        ),
        pytest.param(
            'log_apart(log, 30, "fixed", "%s at 100%", op)\n',
            "m.py:2: msg '%s at 100%' is no %-format",
            id="incomplete-conversion",
        ),
        pytest.param(
            'log_apart(log, 30, "fixed", "rows at 100%%")\n',
            "m.py:2: msg 'rows at 100%%' is given no argument",
            id="unformatted-percent",
        ),
        pytest.param('log_apart(log, 30, "fixed", "%s", *rest)\n', "m.py:2: splats", id="splat"),
        pytest.param(
            'log_apart(log, 30, f"{op} failed", "%s", op)\n',
            "m.py:2: withheld `f'{op} failed'` is not a string constant",
            id="formatted-withheld",
        ),
        pytest.param(
            "say = log_apart\n", "m.py:2: `log_apart` is named other than in a call", id="passed-on"
        ),
        pytest.param(
            "from server.core.diagnostics import log_apart as warn\n",
            "m.py:2: `log_apart` is named other than in a call",
            id="imported-as",
        ),
        pytest.param(
            "W = 'left: %s'\nlog_apart(log, 30, W, 'line')\n",
            "m.py:3: withheld `W` = 'left: %s' holds a `%`",
            id="constant-with-percent",
        ),
        pytest.param(
            "W = 'left'\nW = f'{op}'\nlog_apart(log, 30, W, 'line')\n",
            "m.py:4: withheld `W` is no name its module binds once",
            id="constant-rebound",
        ),
        pytest.param(
            "W = 'left'\nsay = lambda W: log_apart(log, 30, W, 'line')\n",
            "m.py:3: withheld `W` is no name its module binds once",
            id="constant-shadowed",
        ),
        pytest.param(
            "def f(op):\n    withheld = op\n    log_apart(log, 30, withheld, '%s', op)\n",
            "m.py:4: withheld `withheld` is assigned in `f`",
            id="assigned-in-function",
        ),
        pytest.param(
            "def f(op, *, withheld='left: %s'):\n    log_apart(log, 30, withheld, '%s', op)\n",
            "m.py:2: withheld 'left: %s' holds a `%`",
            id="forwarded-default",
        ),
        pytest.param(
            _FORWARDER + "f('x', withheld=op)\n",
            "m.py:4: withheld `op` is no name its module binds once",
            id="forwarded-value",
        ),
        pytest.param(
            _FORWARDER + "g = f\n",
            "m.py:4: `f` forwards `withheld` as withheld and is named other than in a call",
            id="forwarder-passed-on",
        ),
        pytest.param(
            _FORWARDER + "f('x', **kw)\n",
            "m.py:4: a call of `f` splats its arguments",
            id="forwarder-splat",
        ),
        pytest.param(
            "def f(op, *, withheld='left'):\n"
            "    say = lambda withheld: log_apart(log, 30, withheld, '%s', op)\n"
            "    say('bad: %s')\n",
            "m.py:3: withheld `withheld` is assigned in `f`",
            id="forwarded-shadowed",
        ),
        pytest.param(
            "def f(op, withheld='left'):\n    log_apart(log, 30, withheld, '%s', op)\n",
            "m.py:3: withheld `withheld` is a parameter of `f` that a call may pass by position",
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
    its arguments do not fill or one with no arguments that holds a `%`, a splat, a
    `withheld` text that is not fixed (directly, through a module name bound more than
    once, or through a forwarding parameter), or a mention of `log_apart` or of a
    forwarding function other than a call; when it names the problem at another file or
    line; or when it refuses well-formed calls."""
    calls, problems = _census(_Sources({"m.py": _HEAD + source}))
    if problem is None:
        assert calls == 2 and problems == []
    else:
        assert any(p.startswith(problem) for p in problems), problems


def test_a_forwarder_named_like_another_is_judged_on_its_own() -> None:
    """Fails when a function that forwards `withheld` to a forwarder of the same name in
    another module goes unjudged once that one was: its own default holds a `%`."""
    sources = _Sources(
        {
            "m.py": _HEAD + _FORWARDER,
            "n.py": "import m\n"
            "def f(op, *, withheld='failed: %s'):\n"
            "    m.f(op, withheld=withheld)\n",
        }
    )
    assert _census(sources) == (
        1,
        ["n.py:2: withheld 'failed: %s' holds a `%`; it is logged unformatted"],
    )
