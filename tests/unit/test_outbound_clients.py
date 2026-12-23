"""Every server sender checks the outbound host allowlist: an AST walk of server/ (the
commands under server/cli/ run on an operator's machine, not in a server process).

- An httpx client is built only by `server/clients/_http.py` and `server/core/hosts.py`,
  whose clients run `hosts.egress_hook` first, but for `own_address_client`, which sends
  only to the deployment's own public address. Nothing calls httpx's module-level helpers
  (`httpx.get`, `httpx.stream` and the rest), which send through a client of their own.
- A pinned send (the `sni_hostname` extension), which the hook does not check again, is
  made only where the same function vetted its host (`pinned_target` or `vet_host`). A live
  engine's pinned send sets the host of its target's pin, and each function that builds
  that target took the pin from `registrations.pin` or `checklist.reach`, which vet its
  host (`vet_host_addresses`), and returns on a refused pin before building it.
- A module that opens a boto3 client guards it (`guard_boto_client`); the model provider
  that takes only credentials from boto3 sends through the model client.
- The two senders of other libraries, which
  `tests/unit/test_server_senders_follow_no_redirect.py` pins, check before they send.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_FACTORIES = {"server/clients/_http.py", "server/core/hosts.py"}
_CLIENTS = {"AsyncClient", "Client"}
# httpx's module-level senders, each through a client without the hook.
_HELPERS = {"get", "post", "put", "patch", "delete", "head", "options", "stream", "request"}
_SENDERS = _CLIENTS | _HELPERS
_PINNED = {"server/auth/issuer_keys.py", "server/memory/app/classify.py", "server/core/webhooks.py"}
_VETTERS = {"pinned_target", "vet_host"}
# A live engine's module and what builds a target from a pin there, the target class
# included: its sends go to the address of a pin a live vetter returned.
_LIVE_PINNED = {
    "server/live/app/engines/promql.py": frozenset({"_Target", "_target", "_row_target"})
}
# Each live vetter, (module, function), and the test that refuses its pin: the pin's
# `refusal`, or the pin compared with None.
_LIVE_VETTERS = {("registrations", "pin"): "refusal", ("checklist", "reach"): None}
_BOTO_GUARDED = {"server/core/object_store.py", "server/insights/app/analytics_export.py"}
_BOTO_CREDENTIALS_ONLY = {"server/clients/bedrock.py"}
_OTHER_SENDERS = {
    "server/llm/vertex_auth.py": ("_BoundedRequest", "__call__"),
    "server/embedding/local_models.py": ("_EgressChecked", "https_request"),
}


@functools.cache
def _modules() -> tuple[tuple[str, ast.Module], ...]:
    out = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if not name.startswith("server/cli/"):
            out.append((name, ast.parse(path.read_text(encoding="utf-8"))))
    return tuple(out)


def _httpx_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """(names bound to the httpx module, names bound to one of its client classes or
    module-level helpers)."""
    modules, senders = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "httpx":
                    modules.add(alias.asname or "httpx")
        elif isinstance(node, ast.ImportFrom) and node.module == "httpx":
            for alias in node.names:
                if alias.name in _SENDERS:
                    senders.add(alias.asname or alias.name)
    return modules, senders


def _is_client(node: ast.expr, modules: set[str], senders: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return (
            node.attr in _SENDERS and isinstance(node.value, ast.Name) and node.value.id in modules
        )
    return isinstance(node, ast.Name) and node.id in senders


def _client_sites(tree: ast.Module) -> list[int]:
    modules, senders = _httpx_names(tree)
    sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_client(node.func, modules, senders):
            sites.append(node.lineno)
        elif isinstance(node, ast.ClassDef) and any(
            _is_client(b, modules, senders) for b in node.bases
        ):
            sites.append(node.lineno)
    return sorted(sites)


def _called(node: ast.AST) -> set[str]:
    """The last name of every call under `node`."""
    out = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            f = sub.func
            if isinstance(f, ast.Attribute):
                out.add(f.attr)
            elif isinstance(f, ast.Name):
                out.add(f.id)
    return out


def _functions(tree: ast.Module) -> Iterator[tuple[str | None, ast.AST]]:
    """(class name or None, function) for every function, methods with their class."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield None, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef):
                    yield node.name, sub


def test_only_the_two_factories_build_an_httpx_client() -> None:
    found = {
        name: sites
        for name, tree in _modules()
        if name not in _FACTORIES and (sites := _client_sites(tree))
    }
    assert found == {}, (
        "send through a client built by server.clients._http.new_client (or server.core."
        "hosts.egress_client in server/core), never httpx.get and the like, so the egress "
        "check runs first"
    )


def _sni_values(node: ast.AST) -> list[ast.expr]:
    """Each value `node` sets the `sni_hostname` extension to."""
    out: list[ast.expr] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Dict):
            out += [v for k, v in zip(sub.keys, sub.values, strict=True) if _is_sni(k)]
        elif isinstance(sub, ast.Assign) and any(
            isinstance(t, ast.Subscript) and _is_sni(t.slice) for t in sub.targets
        ):
            out.append(sub.value)
        elif isinstance(sub, ast.keyword) and sub.arg == "sni_hostname":
            out.append(sub.value)
    return out


def _is_sni(e: ast.AST | None) -> bool:
    return isinstance(e, ast.Constant) and e.value == "sni_hostname"


def _sets_sni(node: ast.AST) -> bool:
    """Whether `node` sets the `sni_hostname` extension: a dict key, an item assignment or
    a keyword of that name."""
    return bool(_sni_values(node))


def _is_pin_host(e: ast.expr) -> bool:
    """Whether `e` reads `<target>.pin.host`."""
    return (
        isinstance(e, ast.Attribute)
        and e.attr == "host"
        and isinstance(e.value, ast.Attribute)
        and e.value.attr == "pin"
    )


def _live_sni_faults(tree: ast.Module) -> list[str]:
    """Each function of a live engine that sets `sni_hostname` to anything but its
    target's pin host."""
    return [
        f"{fn.name} pins a host other than its target's pin"  # type: ignore[attr-defined]
        for _cls, fn in _functions(tree)
        if not all(_is_pin_host(v) for v in _sni_values(fn))
    ]


def test_a_pinned_send_is_made_only_where_its_host_was_vetted() -> None:
    pinning: dict[str, list[str]] = {}
    for name, tree in _modules():
        for cls, fn in _functions(tree):
            if _sets_sni(fn):
                where = f"{cls}.{fn.name}" if cls else fn.name  # type: ignore[attr-defined]
                if name not in _LIVE_PINNED:
                    assert _called(fn) & _VETTERS, f"{name}::{where} pins an unvetted host"
                pinning.setdefault(name, []).append(where)
        if _sets_sni(tree) and name not in pinning:
            pinning[name] = ["<module>"]
        if name in _LIVE_PINNED:
            assert _live_sni_faults(tree) == [], name
    assert set(pinning) == _PINNED | set(_LIVE_PINNED), pinning


def _call_name(call: ast.Call) -> str | None:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None


def _vetted_names(fn: ast.AST) -> dict[str, tuple[str | None, int]]:
    """Each name a live vetter's pin is bound to in `fn` (`pin = await registrations.pin(..)`,
    or the last name of `results, pin = await checklist.reach(..)`): its refusal test and
    the line it is bound on."""
    out: dict[str, tuple[str | None, int]] = {}
    for sub in ast.walk(fn):
        if not (isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Await)):
            continue
        call = sub.value.value
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and (call.func.value.id, call.func.attr) in _LIVE_VETTERS
        ):
            continue
        target = sub.targets[0]
        if isinstance(target, ast.Tuple):
            target = target.elts[-1]
        if isinstance(target, ast.Name):
            out[target.id] = (_LIVE_VETTERS[(call.func.value.id, call.func.attr)], sub.lineno)
    return out


def _refuses(test: ast.expr, name: str, attr: str | None) -> bool:
    """Whether an `if` test refuses pin `name`: `<name>.<attr>`, or `<name> is None`."""
    if attr is not None:
        return isinstance(test, ast.Attribute) and test.attr == attr and _is_name(test.value, name)
    return (
        isinstance(test, ast.Compare)
        and _is_name(test.left, name)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _is_name(e: ast.AST, name: str) -> bool:
    return isinstance(e, ast.Name) and e.id == name


def _blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists directly inside `stmt`."""
    out = [
        block
        for field in ("body", "orelse", "finalbody")
        if isinstance(block := getattr(stmt, field, None), list)
        and block
        and isinstance(block[0], ast.stmt)
    ]
    out += [h.body for h in getattr(stmt, "handlers", [])]
    out += [c.body for c in getattr(stmt, "cases", [])]
    return out


def _path(block: list[ast.stmt], node: ast.AST) -> list[tuple[list[ast.stmt], int]]:
    """(block, index) from `block` down to the innermost statement list holding `node`."""
    for i, stmt in enumerate(block):
        if any(sub is node for sub in ast.walk(stmt)):
            for inner in _blocks(stmt):
                if deeper := _path(inner, node):
                    return [(block, i), *deeper]
            return [(block, i)]
    return []


def _refused_before(fn: ast.AST, call: ast.Call, name: str, attr: str | None, after: int) -> bool:
    """Whether an `if` that refuses pin `name` and ends in a return or raise runs before
    `call` on its way through `fn`'s blocks, after the line the pin is bound on."""
    for block, i in _path(fn.body, call):  # type: ignore[attr-defined]
        for stmt in block[:i]:
            if (
                isinstance(stmt, ast.If)
                and stmt.lineno > after
                and _refuses(stmt.test, name, attr)
                and isinstance(stmt.body[-1], ast.Return | ast.Raise)
            ):
                return True
    return False


def _live_target_faults(tree: ast.Module, builders: frozenset[str]) -> list[str]:
    """Each function of a live engine that builds a target from a pin it did not take from
    a live vetter, or before refusing that pin; and any pin made or swapped in the module."""
    faults = []
    for _cls, fn in _functions(tree):
        fname = fn.name  # type: ignore[attr-defined]
        if fname in builders:
            continue
        vetted = _vetted_names(fn)
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and _call_name(call) in builders):
                continue
            args = [*call.args, *(k.value for k in call.keywords)]
            used = [a.id for a in args if isinstance(a, ast.Name) and a.id in vetted]
            if not used:
                faults.append(f"{fname} builds a pinned target from a pin it did not vet")
            elif not any(_refused_before(fn, call, n, *vetted[n]) for n in used):
                faults.append(f"{fname} builds a pinned target before refusing a refused pin")
    calls = sorted((c for c in ast.walk(tree) if isinstance(c, ast.Call)), key=lambda c: c.lineno)
    for call in calls:
        if _call_name(call) == "Pinned" or (
            _call_name(call) == "replace" and any(k.arg == "pin" for k in call.keywords)
        ):
            faults.append(f"line {call.lineno} makes a pin no live vetter returned")
    return faults


def test_a_live_engine_builds_a_pinned_target_only_where_it_vetted_the_pin() -> None:
    modules = dict(_modules())
    for name, builders in _LIVE_PINNED.items():
        assert _live_target_faults(modules[name], builders) == [], name
        assert any(
            _call_name(c) in builders
            for _cls, fn in _functions(modules[name])
            if fn.name not in builders  # type: ignore[attr-defined]
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
        ), f"{name}: no function builds a pinned target"


# Each fault the live rule must find: a send pinned to another host, a target built from
# an unvetted pin, behind a test that refuses nothing, before its refusal, inline, and
# with its pin swapped.
_PLANTED_ENGINE = """
async def by_header(client, target):
    await client.get(target.base, extensions={"sni_hostname": target.headers["Host"]})

async def unvetted(row, opts):
    return _row_target(row, opts, other_pin(row), "")

async def unrefused(row, opts):
    pin = await registrations.pin(row)
    if not pin.host:
        return None
    detail = pin.refusal
    return _row_target(row, opts, pin, detail)

async def refused_late(c, opts):
    results, pin = await checklist.reach(c)
    target = _target(opts, pin)
    if pin is None:
        return None
    return target

async def inline(row, headers):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    return _Target(row.host, headers, Pinned(row.host, "", "", ()))

async def swapped(row, opts, other):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    return replace(_row_target(row, opts, pin, ""), pin=other)
"""


def test_the_live_rule_finds_a_planted_engine_s_faults() -> None:
    planted = ast.parse(_PLANTED_ENGINE)
    assert _live_sni_faults(planted) == ["by_header pins a host other than its target's pin"]
    assert _live_target_faults(planted, _LIVE_PINNED["server/live/app/engines/promql.py"]) == [
        "unvetted builds a pinned target from a pin it did not vet",
        "unrefused builds a pinned target before refusing a refused pin",
        "refused_late builds a pinned target before refusing a refused pin",
        "inline builds a pinned target from a pin it did not vet",
        "line 26 makes a pin no live vetter returned",
        "line 32 makes a pin no live vetter returned",
    ]


def _boto_opens(tree: ast.Module) -> list[ast.Call]:
    """Each `<session or boto3>.client("<service>", ...)` call."""
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "client"
        and n.args
        and isinstance(n.args[0], ast.Constant)
        and isinstance(n.args[0].value, str)
    ]


def _guarded(tree: ast.Module) -> set[ast.AST]:
    """The calls passed straight to `guard_boto_client`."""
    return {
        n.args[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute | ast.Name)
        and (n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id) == "guard_boto_client"
        and n.args
    }


def test_every_boto3_client_is_guarded() -> None:
    opening: set[str] = set()
    for name, tree in _modules():
        if not any(
            isinstance(n, ast.Import | ast.ImportFrom)
            and any(a.name.startswith("boto3") for a in n.names)
            or isinstance(n, ast.ImportFrom)
            and (n.module or "").startswith("boto3")
            for n in ast.walk(tree)
        ):
            continue
        opens = _boto_opens(tree)
        if not opens:
            continue
        opening.add(name)
        if name in _BOTO_CREDENTIALS_ONLY:
            continue
        guarded = _guarded(tree)
        unguarded = [n.lineno for n in opens if n not in guarded]
        assert not unguarded, f"{name}:{unguarded} opens a boto3 client without guard_boto_client"
    assert opening == _BOTO_GUARDED | _BOTO_CREDENTIALS_ONLY


def test_the_senders_of_other_libraries_check_before_they_send() -> None:
    trees = dict(_modules())
    for name, (cls, fn_name) in _OTHER_SENDERS.items():
        fns = [fn for c, fn in _functions(trees[name]) if c == cls and fn.name == fn_name]  # type: ignore[attr-defined]
        assert fns, f"{name} has no {fn_name}"
        assert "egress_check" in _called(fns[0]), f"{name}::{fn_name} sends unchecked"


def test_the_scan_finds_a_planted_client_and_an_unvetted_pin() -> None:
    planted = ast.parse(
        "import httpx as h\nfrom httpx import Client, post as send\nc = h.AsyncClient()\n"
        "class S(Client): pass\nh.get('u')\nwith h.stream('GET', 'u'): pass\nsend('u')\n"
        "h.Response(200)\n"
    )
    assert _client_sites(planted) == [3, 4, 5, 6, 7]
    fn = ast.parse("async def send(c):\n    await c.get('u', extensions={'sni_hostname': 'x'})\n")
    (_, node), *_ = _functions(fn)
    assert _sets_sni(node) and not _called(node) & _VETTERS
