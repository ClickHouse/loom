"""Every save of a bot runs to its end under that bot's lock (`machines.save`,
`grant_claims.bot_change`, `grant_claims.to_its_end_within_claims`).

`machines.save` writes the row it is given and takes no claim, so whether a save reads
and writes under the bot's lock is a property of its caller. The census reads the sources
under server/, scripts/, bench/ and dev/ and holds:

1. a save of the registry is a call of `save` on a name bound to the module
   `server.auth.machines`, of a name imported from it, or the bare `save(...)` inside that
   module; a `save` of any other module is not one. A reference to the registry's `save`
   that is not a call fails: the census cannot place a save handed on by name;
2. the save is under the bot's lock: its call sits in the body of an `async with` one of
   whose items is a `bot_change(...)` call, or in the body of an `async with` after a
   statement of that body that awaits `enter_async_context(bot_change(...))` on the name
   the `async with` binds. The walk up stops at the enclosing function. When the save sits
   in a local function, every use of that function's name in the enclosing function is a
   call so placed;
3. the save runs to its end within the claims: the call rule 2 placed (the save's own, or
   each call of its local function) is the first argument of
   `to_its_end_within_claims(...)`;
4. the census is not vacuous: it finds the saves of a release, a create or replace and a
   disable, and a made-up source fails for each way a save can miss rules 1 to 3."""

from __future__ import annotations

import ast
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
SCANNED = ("server", "scripts", "bench", "dev")
REGISTRY = "server.auth.machines"
REGISTRY_PATH = "server/auth/machines.py"
LOCK = "bot_change"
TO_ITS_END = "to_its_end_within_claims"

Def = ast.FunctionDef | ast.AsyncFunctionDef
Parents = dict[ast.AST, ast.AST]


@dataclass(frozen=True)
class Save:
    """One save of the registry: its file, its line and the outermost function around it."""

    path: str
    line: int
    function: str


def _dotted(node: ast.expr) -> str | None:
    """`a.b.c` for a Name or a chain of attributes on one, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


def _imported_from(path: str, node: ast.ImportFrom) -> str:
    """The module an `import from` names, a relative one resolved against `path`."""
    if not node.level:
        return node.module or ""
    package = path.removesuffix(".py").split("/")[:-1]
    base = package[: len(package) - (node.level - 1)]
    return ".".join([*base, *([node.module] if node.module else [])])


def _bound(path: str, tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names `tree` binds to the registry module, and those it binds to its `save`."""
    modules, saves = {REGISTRY}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == REGISTRY and a.asname}
        elif isinstance(node, ast.ImportFrom):
            source = _imported_from(path, node)
            for a in node.names:
                if f"{source}.{a.name}" == REGISTRY:
                    modules.add(a.asname or a.name)
                elif source == REGISTRY and a.name == "save":
                    saves.add(a.asname or a.name)
    if path == REGISTRY_PATH:
        saves.add("save")
    return modules, saves


def _callee(node: ast.AST) -> str | None:
    """The name a call calls (`f(...)` or `x.f(...)`), else None."""
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Name):
        return node.func.id
    return node.func.attr if isinstance(node.func, ast.Attribute) else None


def _enters_lock(statement: ast.stmt, stacks: set[str]) -> bool:
    """`await <stack>.enter_async_context(bot_change(...))` as a statement."""
    if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Await)):
        return False
    call = statement.value.value
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "enter_async_context"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id in stacks
        and bool(call.args)
        and _callee(call.args[0]) == LOCK
    )


def _under_lock(call: ast.AST, parents: Parents) -> bool:
    """Whether `call` is under a bot's lock inside the function it sits in."""
    node = call
    while (up := parents.get(node)) is not None and not isinstance(up, Def | ast.Lambda):
        if isinstance(up, ast.AsyncWith) and any(node is s for s in up.body):
            if any(_callee(item.context_expr) == LOCK for item in up.items):
                return True
            stacks = {
                item.optional_vars.id
                for item in up.items
                if isinstance(item.optional_vars, ast.Name)
            }
            for statement in up.body:
                if statement is node:
                    break
                if _enters_lock(statement, stacks):
                    return True
        node = up
    return False


def _function_around(node: ast.AST, parents: Parents) -> Def | None:
    """The function `node` sits in: None at module level, in a class body or in a
    lambda, which has no name a call could be traced by."""
    while (up := parents.get(node)) is not None:
        if isinstance(up, Def):
            return up
        if isinstance(up, ast.ClassDef | ast.Lambda):
            return None
        node = up
    return None


def _placed(call: ast.Call, parents: Parents) -> list[ast.Call] | None:
    """The calls that run `call` under the bot's lock: itself, or each call of the local
    function it sits in. None when one of them is not under the lock."""
    if _under_lock(call, parents):
        return [call]
    local = _function_around(call, parents)
    outer = _function_around(local, parents) if local is not None else None
    if local is None or outer is None:
        return None
    placed: list[ast.Call] = []
    for use in ast.walk(outer):
        if not (isinstance(use, ast.Name) and use.id == local.name):
            continue
        calling = parents[use]
        if not (isinstance(calling, ast.Call) and calling.func is use):
            return None  # handed on by name
        inner = _placed(calling, parents)
        if inner is None:
            return None
        placed += inner
    return placed or None


def _run_to_its_end(site: ast.Call, parents: Parents) -> bool:
    """Whether `site` is the first argument of `to_its_end_within_claims(...)`."""
    run = parents.get(site)
    return (
        isinstance(run, ast.Call)
        and _callee(run) == TO_ITS_END
        and bool(run.args)
        and run.args[0] is site
    )


def _outermost(node: ast.AST, parents: Parents) -> str:
    """The name of the outermost function around `node`."""
    name = "<module>"
    while (up := parents.get(node)) is not None:
        if isinstance(up, Def):
            name = up.name
        node = up
    return name


def census(sources: Mapping[str, str]) -> tuple[list[Save], list[str]]:
    """The saves of the registry in `sources` (repository path -> text), and what fails
    rules 1 to 3, each as `path:line: reason`."""
    saves: list[Save] = []
    failures: list[str] = []
    for path, text in sorted(sources.items()):
        tree = ast.parse(text)
        modules, names = _bound(path, tree)
        parents: Parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                is_save = node.attr == "save" and _dotted(node.value) in modules
            else:
                is_save = (
                    isinstance(node, ast.Name)
                    and node.id in names
                    and isinstance(node.ctx, ast.Load)
                )
            if not is_save:
                continue
            at = f"{path}:{node.lineno}"
            call = parents.get(node)
            if not (isinstance(call, ast.Call) and call.func is node):
                failures.append(f"{at}: the registry's save is referenced, not called")
                continue
            saves.append(Save(path, node.lineno, _outermost(node, parents)))
            placed = _placed(call, parents)
            if placed is None:
                failures.append(f"{at}: the save is not under the bot's lock ({LOCK})")
                continue
            failures += [
                f"{at}: the save (line {site.lineno}) is not run to its end ({TO_ITS_END})"
                for site in placed
                if not _run_to_its_end(site, parents)
            ]
    return sorted(saves, key=lambda save: (save.path, save.line)), sorted(failures)


def _repository() -> dict[str, str]:
    """Every source under the scanned folders that names the registry module."""
    sources = {}
    for folder in SCANNED:
        for file in sorted((REPO / folder).rglob("*.py")):
            path, text = file.relative_to(REPO).as_posix(), file.read_text(encoding="utf-8")
            # Every import form of the module holds the word; the module itself need not.
            if "machines" in text or path == REGISTRY_PATH:
                sources[path] = text
    return sources


def test_every_save_of_a_bot_runs_to_its_end_under_the_bots_lock() -> None:
    saves, failures = census(_repository())
    assert failures == []
    found = {(save.path, save.function) for save in saves}
    assert {
        (REGISTRY_PATH, "forget_namespace"),  # a release
        ("server/identity/app/account_admin.py", "_save_checked"),  # a create or replace
        ("server/identity/app/account_admin.py", "disable_bot"),
    } <= found


_HEAD = """
from contextlib import AsyncExitStack
from server.auth import machines
from server.auth.grant_claims import bot_change, to_its_end_within_claims
"""

_HELD = (
    _HEAD
    + """
async def under_the_lock(bot, by):
    async with bot_change(bot["name"]):
        await to_its_end_within_claims(machines.save(bot, by=by, active=True), name="x")

async def on_the_exit_stack(bot, by):
    async def save():
        await machines.save(bot, by=by, active=True)

    async with AsyncExitStack() as held:
        await held.enter_async_context(bot_change(bot["name"]))
        try:
            await to_its_end_within_claims(save(), name="x")
        finally:
            pass
"""
)

_MISSES = {
    "a save after the lock's block": (
        """
async def change(bot, by):
    async with bot_change(bot["name"]):
        pass
    await to_its_end_within_claims(machines.save(bot, by=by, active=True), name="x")
""",
        "not under the bot's lock",
    ),
    "a local save called after the block": (
        """
async def change(bot, by):
    async def save():
        await machines.save(bot, by=by, active=True)

    async with bot_change(bot["name"]):
        pass
    await to_its_end_within_claims(save(), name="x")
""",
        "not under the bot's lock",
    ),
    "a local save called before the lock is entered on the exit stack": (
        """
async def change(bot, by):
    async def save():
        await machines.save(bot, by=by, active=True)

    async with AsyncExitStack() as held:
        await to_its_end_within_claims(save(), name="x")
        await held.enter_async_context(bot_change(bot["name"]))
""",
        "not under the bot's lock",
    ),
    "a local save handed on by name": (
        """
async def change(bot, by, run):
    async def save():
        await machines.save(bot, by=by, active=True)

    async with bot_change(bot["name"]):
        await run(save)
""",
        "not under the bot's lock",
    ),
    "a save awaited plainly under the lock": (
        """
async def change(bot, by):
    async with bot_change(bot["name"]):
        await machines.save(bot, by=by, active=True)
""",
        "not run to its end",
    ),
    "a lock entered on another stack": (
        """
async def change(bot, by, other):
    async with AsyncExitStack() as held:
        await other.enter_async_context(bot_change(bot["name"]))
        await to_its_end_within_claims(machines.save(bot, by=by, active=True), name="x")
""",
        "not under the bot's lock",
    ),
    "the registry's save handed on by name": (
        """
async def change(bot, by, run):
    async with bot_change(bot["name"]):
        await run(machines.save, bot)
""",
        "referenced, not called",
    ),
}


def test_the_made_up_saves_that_hold_the_rules_pass() -> None:
    saves, failures = census({"server/made_up.py": _HELD})
    assert failures == []
    assert [save.function for save in saves] == ["under_the_lock", "on_the_exit_stack"]


@pytest.mark.parametrize("miss", sorted(_MISSES))
def test_a_made_up_save_that_misses_a_rule_fails(miss: str) -> None:
    source, reason = _MISSES[miss]
    _, failures = census({"server/made_up.py": _HEAD + source})
    line = next(
        n for n, text in enumerate((_HEAD + source).splitlines(), 1) if "machines.save" in text
    )
    assert len(failures) == 1, failures
    assert failures[0].startswith(f"server/made_up.py:{line}: ") and reason in failures[0]


@pytest.mark.parametrize(
    "bound, call",
    [
        ("from server.auth import machines", "machines.save(bot, by=by, active=True)"),
        ("from server.auth import machines as registry", "registry.save(bot, by=by, active=True)"),
        ("import server.auth.machines", "server.auth.machines.save(bot, by=by, active=True)"),
        ("import server.auth.machines as registry", "registry.save(bot, by=by, active=True)"),
        ("from server.auth.machines import save", "save(bot, by=by, active=True)"),
        ("from server.auth.machines import save as keep", "keep(bot, by=by, active=True)"),
        ("from . import machines", "machines.save(bot, by=by, active=True)"),
        ("from .machines import save", "save(bot, by=by, active=True)"),
    ],
)
def test_a_save_is_found_under_every_import_form(bound: str, call: str) -> None:
    source = f"{bound}\n\nasync def change(bot, by):\n    await {call}\n"
    saves, failures = census({"server/auth/made_up.py": source})
    assert [(save.line, save.function) for save in saves] == [(4, "change")]
    assert len(failures) == 1 and "not under the bot's lock" in failures[0]


def test_a_bare_save_is_the_registrys_only_in_its_own_module() -> None:
    source = "async def change(bot, by):\n    await save(bot, by=by, active=True)\n"
    saves, _ = census({REGISTRY_PATH: source})
    assert [save.line for save in saves] == [2]
    assert census({"server/auth/other.py": source}) == ([], [])


def test_a_save_of_another_module_is_not_the_registrys() -> None:
    source = """
from server.auth import machines, pg_machines

async def change(row, session):
    await pg_machines.save(row)
    await session.save(row)
    machines.subject(row["name"])
"""
    assert census({"server/auth/made_up.py": source}) == ([], [])
