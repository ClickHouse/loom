"""A stored answer of a call addressed by a row's id is served to a caller who holds the
op's role on the namespace that held the row when the answer was stored. Any other repeat
of the key runs as a call with no key: its handler answers, as for an id no namespace
holds where the caller does not reach the row. An op that names its namespace is decided
by the role gate, before the stored answer is read, and then on the checks its answer
records (`tests/unit/test_replay_handler_checks.py`).

The cases run on the transports of `tests.unit.test_restricted_access_row_by_id`: probe
ops behind the real router and MCP dispatch, the real role gate, `gates.admitted`,
`namespace_for_id` and `authz.row_in_scope`. The grant read, the classification and the
idempotency store are stand-ins. The token names `n`, `sealed` and `home` of org `o`;
`n`, `sealed` and `vault` are restricted."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import inspect
import runpy
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.identity.app.namespace_classification as nc
import server.memory.store as memory_repo
import server.observability.budgets as budgets
import tests.unit.test_restricted_access_row_by_id as by_id_cases
from server.auth import authz
from server.core import idempotency, request_work
from server.core.errors import AuthInsufficientError
from server.core.label_scope import ItemRef
from server.identity.domain.read_scope import honours_read_scope
from server.memory.api.models_labels import Disclosure
from server.memory.app import decision_mirror, decision_review, disclosure
from server.operations import registry
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import post_rows
from tests.unit.nesting_transports import probe
from tests.unit.test_ledger_row_handler_namespace import (
    _ASKS_THE_RULES,
    _FINDS_IT_FOR,
    _FINDS_THE_NAMESPACE,
    _MID,
    _NOTES_FOR_THE_LOOKUPS,
    _UNHELD,
    _function_of,
)
from tests.unit.test_restricted_access_row_by_id import (
    _BY_KEY,
    _HOLDERS,
    _PLAIN,
    _RESTRICTED,
    _UPDATE,
    _Env,
    _Named,
    _Out,
    _serve,
    _sign_in,
    _token,
)

_FOUND = {"found": True}
_MISSING = {"found": False}
_ITEM = ItemRef("docs~mirror", "doc://plan")  # an item of a mirrored document
_TRANSPORTS = pytest.mark.parametrize("transport", ["http", "mcp"])


@dataclasses.dataclass
class _Served:
    env: _Env
    rows: list[Any]  # each ledger row a call left
    holders: dict[str, list[str]]  # the namespaces that hold each id, as the handler reads them
    lookups: list[str]  # each id a handler looked the holders of up
    reach: list[str]  # each namespace `authz.row_in_scope` was asked
    no_grant: set[str]  # the namespaces the caller holds no direct grant on
    cache_reads: list[str]  # each row key the stored answer was read under
    classified: list[str]  # one entry per read of the namespace classification
    noting: Operation  # names `n`, which the gate checks; its handler notes `home`


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> _Served:
    rows: list[Any] = []
    holders = {memory_id: list(held) for memory_id, held in _HOLDERS.items()}
    lookups: list[str] = []
    reach: list[str] = []
    no_grant: set[str] = set()
    cache_reads: list[str] = []
    classified: list[str] = []

    async def _notes_home(_inp: Any) -> _Out:
        # As a handler does that another op's handler calls.
        return _Out(found=await authz.row_in_scope("o", "home", Role.VIEWER, files_row=True))

    noting = probe("test.get_noting", _Named, _Out, _notes_home)
    env = _serve(monkeypatch, rows=rows, also=[noting])

    async def _holders(_org: str, memory_id: str, **_: Any) -> list[str]:
        lookups.append(memory_id)
        return holders.get(memory_id, [])

    async def _grant(_org: str, namespace: str, _subject: str) -> Role | None:
        return None if namespace in no_grant else Role.ADMIN

    row_in_scope, check = authz.row_in_scope, idempotency.check
    query_all = by_id_cases._Classification.query_all

    async def _row_in_scope(org: str, namespace: str, *args: Any, **kw: Any) -> bool:
        reach.append(namespace)
        return await row_in_scope(org, namespace, *args, **kw)

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        cache_reads.append(key)
        return await check(key, body_hash)

    async def _query_all(self: Any, sql: str, params: Any = None) -> list[dict[str, Any]]:
        classified.append(sql)
        return await query_all(self, sql, params)

    monkeypatch.setattr(memory_repo, "namespaces_of_id", _holders)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(by_id_cases._Classification, "query_all", _query_all)
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, noting.name, noting)
    return _Served(
        env, rows, holders, lookups, reach, no_grant, cache_reads, classified, noting=noting
    )


def _answer(
    served: _Served, op: Operation, body: dict[str, Any], transport: str, key: str = ""
) -> tuple[Any, bool]:
    """`body` sent to `op` over `transport` and served, with no classification snapshot
    kept from an earlier call: the answer, and whether it is marked a replay."""
    nc._cache.clear()
    if transport == "http":
        response = served.env.wired.post(op, body, key)
        assert response.status_code == 200, response.text
        return response.json(), response.headers.get("X-Idempotent-Replay") == "true"
    answer = served.env.wired.call(op, body, key)
    assert answer["isError"] is False, answer
    return answer["structuredContent"], answer.get("_meta") == {"idempotentReplay": True}


def _refusal(
    served: _Served, op: Operation, body: dict[str, Any], transport: str, key: str
) -> tuple[int, str]:
    """The status and code a refused call is answered."""
    nc._cache.clear()
    if transport == "http":
        response = served.env.wired.post(op, body, key)
        return response.status_code, response.json()["detail"]["code"]
    answer = served.env.wired.call(op, body, key)
    return (403 if answer["isError"] else 200), answer["structuredContent"]["code"]


def _left(served: _Served) -> tuple[int, int, int, int]:
    """How many restricted-access rows, handler lookups, ledger rows and checks of a
    row's namespace the calls so far left."""
    return len(served.env.audit), len(served.lookups), len(served.rows), len(served.reach)


def _is_run_as_with_no_key(served: _Served, transport: str, key: str, memory_id: str) -> None:
    """The repeat of `key` runs its handler once and is answered as the same call of an id
    no namespace holds: no replay marker, no restricted-access row, a ledger row under no
    namespace, and no stored answer changed."""
    audit, lookups, rows, _ = _left(served)
    stored = dict(served.env.wired.stored)
    body = {**_UPDATE, "memory_id": memory_id}
    assert _answer(served, served.env.by_id, body, transport, key) == (_MISSING, False)
    assert served.env.audit[audit:] == []
    assert served.lookups[lookups:] == [memory_id]
    (row,) = served.rows[rows:]
    assert (row.success, row.org, row.namespace) == (True, "o", "-")
    assert served.env.wired.stored == stored
    unheld = {**_UPDATE, "memory_id": _UNHELD}
    assert _answer(served, served.env.by_id, unheld, transport) == (_MISSING, False)


@_TRANSPORTS
def test_a_repeat_by_id_after_the_grant_is_gone_is_answered_as_for_a_missing_row(
    served: _Served, transport: str
) -> None:
    """Fails when a keyed call by id, repeated by a caller who holds no grant on the
    restricted namespace that holds the row, is not answered as the same call of an id
    no namespace holds: when it carries the stored `found: true` or the replay marker,
    runs no handler, or leaves a restricted-access row."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    served.no_grant.add("n")
    _is_run_as_with_no_key(served, transport, key, _MID)


def _a_token_that_no_longer_names_it(served: _Served, monkeypatch: pytest.MonkeyPatch) -> None:
    token = dataclasses.replace(_token(), namespaces=("sealed",))
    _sign_in(served.env, monkeypatch, token)


def _a_namespace_restricted_since(served: _Served, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(by_id_cases, "_RESTRICTED", (*_RESTRICTED, "home"))
    served.no_grant.add("home")


@_TRANSPORTS
@pytest.mark.parametrize(
    ("memory_id", "since"),
    [(_MID, _a_token_that_no_longer_names_it), (_PLAIN, _a_namespace_restricted_since)],
)
def test_a_repeat_by_id_whose_caller_no_longer_reaches_the_namespace_runs_as_with_no_key(
    served: _Served, monkeypatch: pytest.MonkeyPatch, memory_id: str, since: Any, transport: str
) -> None:
    """Fails when a keyed call by id is answered from the stored answer after the token of
    the same subject stopped naming the namespace that holds the row, or after that
    namespace became restricted while the caller holds no direct grant on it."""
    key = f"key-{transport}"
    body = {**_UPDATE, "memory_id": memory_id}
    assert _answer(served, served.env.by_id, body, transport, key) == (_FOUND, False)
    since(served, monkeypatch)
    _is_run_as_with_no_key(served, transport, key, memory_id)


def _restricted_with_the_grant_kept(served: _Served, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(by_id_cases, "_RESTRICTED", (*_RESTRICTED, "home"))


def _nothing(_served: _Served, _monkeypatch: pytest.MonkeyPatch) -> None:
    return None


@_TRANSPORTS
@pytest.mark.parametrize(
    ("memory_id", "namespace", "since"),
    [(_MID, "n", _nothing), (_PLAIN, "home", _restricted_with_the_grant_kept)],
)
def test_a_served_repeat_by_id_leaves_the_row_a_first_call_leaves(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    memory_id: str,
    namespace: str,
    since: Any,
    transport: str,
) -> None:
    """Fails when a keyed call by id repeated by a caller who holds the op's role on the
    namespace that holds the row (with nothing changed, or once that namespace became
    restricted and the caller kept a direct grant) is not answered the stored body with
    the replay marker, runs a handler, leaves another `namespace.restricted_access` row
    than the same call with no key leaves, or a ledger row filed outside that namespace."""
    key = f"key-{transport}"
    body = {**_UPDATE, "memory_id": memory_id}
    assert _answer(served, served.env.by_id, body, transport, key) == (_FOUND, False)
    since(served, monkeypatch)
    audit, lookups, rows, _ = _left(served)
    assert _answer(served, served.env.by_id, body, transport, key) == (_FOUND, True)
    repeat, served.env.audit[audit:] = served.env.audit[audit:], []
    assert served.lookups[lookups:] == []
    (row,) = served.rows[rows:]
    assert (row.success, row.org, row.namespace) == (True, "o", namespace)
    assert _answer(served, served.env.by_id, body, transport) == (_FOUND, False)
    (with_no_key,) = served.env.audit[audit:]
    assert repeat == [with_no_key]
    assert (with_no_key["namespace"], with_no_key["op"]) == (namespace, served.env.by_id.name)


@_TRANSPORTS
@pytest.mark.parametrize("held_by", [["vault"], []])
def test_a_repeat_by_id_is_checked_on_the_namespace_that_held_the_row(
    served: _Served, held_by: list[str], transport: str
) -> None:
    """Fails when a keyed call by id, repeated after the row moved to a namespace the
    token does not name or was deleted, is not answered the stored body: the namespace
    checked is the one that held the row when the answer was stored, and the id is not
    looked up again."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    served.holders[_MID] = held_by
    _, lookups, _, reach = _left(served)
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, True)
    assert served.lookups[lookups:] == []
    assert served.reach[reach:] == ["n"]


@_TRANSPORTS
def test_a_caller_who_gets_the_grant_back_gets_the_stored_answer(
    served: _Served, transport: str
) -> None:
    """Fails when the repeat a caller without the grant was refused the stored answer for
    changed or removed that answer: with the grant back, the same key is answered the
    stored body with the replay marker and runs no handler."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    served.no_grant.add("n")
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_MISSING, False)
    served.no_grant.clear()
    _, lookups, _, _ = _left(served)
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, True)
    assert served.lookups[lookups:] == []


def _key_refusal(
    served: _Served, op: Operation, body: dict[str, Any], transport: str, key: str
) -> tuple[int | None, str]:
    """The code a call refused for its key is answered, and its HTTP status: None over
    MCP, where the refusal is a tool result marked an error. "" for a call that is not
    refused."""
    nc._cache.clear()
    if transport == "http":
        response = served.env.wired.post(op, body, key)
        return response.status_code, response.json().get("detail", {}).get("code", "")
    answer = served.env.wired.call(op, body, key)
    return None, answer["structuredContent"].get("code", "") if answer["isError"] else ""


@_TRANSPORTS
def test_a_key_in_use_is_answered_before_the_check_of_the_recorded_namespace(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a caller who holds no grant on the namespace the stored answer of its
    key records, so is not served that answer, is not answered 409 IDEMPOTENT_CONFLICT
    for another body under the key, or 503 IDEMPOTENT_IN_PROGRESS while a request with
    the key still runs: when either call runs a handler, asks a check of a row's
    namespace, leaves a restricted-access row or changes the stored answer."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    served.no_grant.add("n")
    stored = dict(served.env.wired.stored)
    left = _left(served)
    status = {"http": (409, 503), "mcp": (None, None)}[transport]
    another = {**_UPDATE, "memory_id": _PLAIN}
    assert _key_refusal(served, served.env.by_id, another, transport, key) == (
        status[0],
        "IDEMPOTENT_CONFLICT",
    )

    async def _still_running(_key: str, _body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=None, conflict=True, in_progress=True)

    monkeypatch.setattr(idempotency, "check", _still_running)
    assert _key_refusal(served, served.env.by_id, _UPDATE, transport, key) == (
        status[1],
        "IDEMPOTENT_IN_PROGRESS",
    )
    audit, lookups, rows, reach = left
    assert _left(served) == (audit, lookups, rows + 2, reach)
    assert [(row.success, row.error_code) for row in served.rows[rows:]] == [
        (False, "IDEMPOTENT_CONFLICT"),
        (False, "IDEMPOTENT_IN_PROGRESS"),
    ]
    assert served.env.wired.stored == stored


@_TRANSPORTS
@pytest.mark.parametrize(
    ("unverified", "answer", "namespace"), [(1, _FOUND, "n"), (2, _MISSING, "-")]
)
def test_a_repeat_whose_check_cannot_be_verified_is_not_served_and_is_the_servers(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    unverified: int,
    answer: dict[str, bool],
    namespace: str,
    transport: str,
) -> None:
    """Fails when a keyed call by id is served the stored answer although the check of
    the namespace it records could not be verified (a read it needs failed), or when that
    call, which runs as one sent with no key, is not filed as the server's: the failed
    read decided that the stored answer was not served, whether the handler's own check
    was then verified or could not be verified either."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    row_reach, asked = authz.row_reach, []

    async def _unreadable_at_first(org: str, namespace: str, *args: Any) -> bool | None:
        asked.append(namespace)
        return None if len(asked) <= unverified else await row_reach(org, namespace, *args)

    monkeypatch.setattr(authz, "row_reach", _unreadable_at_first)
    _, lookups, rows, _ = _left(served)
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (answer, False)
    assert (asked, served.lookups[lookups:]) == (["n", "n"], [_MID])
    (row,) = served.rows[rows:]
    assert (row.success, row.status_class, row.namespace) == (True, "server", namespace)


@_TRANSPORTS
def test_an_answer_that_records_nothing_is_not_served_for_an_op_by_id(
    served: _Served, transport: str
) -> None:
    """Fails when a stored answer that records no namespace is served for an op addressed
    by a row's id, where no check can be made, or is not served for an op that names its
    namespace, which the role gate checked."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    assert _answer(served, served.env.by_key, _BY_KEY, transport, key) == (_FOUND, False)
    assert sorted(served.env.wired.recorded.values()) == ["", "n"]
    served.env.wired.recorded.clear()
    _, lookups, _, _ = _left(served)
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    assert served.lookups[lookups:] == [_MID]
    assert _answer(served, served.env.by_key, _BY_KEY, transport, key) == (_FOUND, True)


@_TRANSPORTS
def test_an_answer_as_for_a_missing_row_is_served_with_no_check(
    served: _Served, transport: str
) -> None:
    """Fails when the stored answer of a call by id whose handler admitted the caller on no
    namespace (no namespace holds the id) records a namespace, is not served to its
    repeat, or is served after a check of a namespace: there is none to check."""
    key = f"key-{transport}"
    unheld = {**_UPDATE, "memory_id": _UNHELD}
    assert _answer(served, served.env.by_id, unheld, transport, key) == (_MISSING, False)
    assert list(served.env.wired.recorded.values()) == ["-"]
    _, lookups, _, reach = _left(served)
    assert _answer(served, served.env.by_id, unheld, transport, key) == (_MISSING, True)
    assert (served.lookups[lookups:], served.reach[reach:]) == ([], [])


@_TRANSPORTS
def test_a_repeat_naming_its_namespace_is_decided_by_the_role_gate_alone(
    served: _Served, transport: str
) -> None:
    """Fails when the repeat of a keyed call to an op that names its namespace is answered
    otherwise than by the role gate and the stored answer alone: with nothing changed it
    is the stored body with the gate's restricted-access row, after no check of a row's
    namespace and the classification reads the first call made; with the grant gone it is
    403 AUTH_INSUFFICIENT before the stored answer is read."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_key, _BY_KEY, transport, key) == (_FOUND, False)
    (first,) = served.env.audit
    reads = len(served.classified)
    assert _answer(served, served.env.by_key, _BY_KEY, transport, key) == (_FOUND, True)
    assert served.env.audit == [first, first]
    assert len(served.classified) == 2 * reads
    assert served.reach == []
    served.no_grant.add("n")
    cache_reads = len(served.cache_reads)
    assert _refusal(served, served.env.by_key, _BY_KEY, transport, key) == (
        403,
        "AUTH_INSUFFICIENT",
    )
    assert len(served.cache_reads) == cache_reads


@_TRANSPORTS
def test_a_narrowed_token_is_refused_before_the_cache(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a keyed call by id repeated under a token of the same subject narrowed to
    one user reads the stored answer: the read-scope gate refuses it first."""
    key = f"key-{transport}"
    assert _answer(served, served.env.by_id, _UPDATE, transport, key) == (_FOUND, False)
    narrowed = dataclasses.replace(_token(), read_scope="own_user", read_user_id="u2")
    _sign_in(served.env, monkeypatch, narrowed)
    cache_reads = len(served.cache_reads)
    assert _refusal(served, served.env.by_id, _UPDATE, transport, key) == (
        403,
        "AUTH_INSUFFICIENT",
    )
    assert len(served.cache_reads) == cache_reads


# A function `_FINDS_IT_FOR` lists that looks the id's namespace up only to refuse the
# call there: (file, function) -> the function its caller answers through once it returns,
# which drops the namespace the lookup noted. It hands its caller no namespace and a
# refusal keeps no stored answer, so no stored answer records that namespace as the row's.
# The answer of a call that goes on records the lookup's check with the role it asked, and
# a repeat is asked that role there (`tests/unit/test_replay_handler_checks.py`).
_ONLY_REFUSES_THERE = {("server/memory/app/share.py", "refuse_unwritten"): "_no_live_row"}
# A function `_FINDS_IT_FOR` lists that looks the id's namespace up as a viewer, for a
# call its caller need only read the row to make: (file, function) -> the check its caller
# awaits before any answer but the one for an id no namespace holds. That check refuses a
# caller who does not hold the op's role on the namespace the call writes to, so no answer
# is served on the lookup's role alone. A stored answer records the namespace the lookup
# noted, and a repeat is asked the op's role there, as for every op by id.
_READS_THE_ROW_THERE = {
    ("server/memory/app/disclose_row.py", "_read_row"): (
        "server/memory/app/disclosure.py",
        "decide",
    )
}


def _called(call: ast.Call) -> str:
    """The name `call` calls a function by: an attribute's last name, or a bare name."""
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _checks_of_the_rows_namespace(op: Operation) -> list[ast.Call]:
    """Each call in the functions that find the namespace of the row `op` acts on that
    notes that namespace: of a lookup (`_FINDS_THE_NAMESPACE`), of a function the lookups
    answer through (`_NOTES_FOR_THE_LOOKUPS`), of `note_row_namespace` itself, or of a
    check that passes `files_row` as anything but the constant `False` (a check written
    `False` files no note): one handed on from a caller, or computed, may be true. The
    functions, each read once, are every function `_ASKS_THE_RULES` lists for the op, its
    handler among them, and the finders `_FINDS_IT_FOR` lists for any of those, or for a
    finder already among them. A function of `_ONLY_REFUSES_THERE` or of
    `_READS_THE_ROW_THERE` is left out: a case of its own checks each."""
    handler = inspect.unwrap(op.handler)
    where = (inspect.getmodule(handler).__name__.replace(".", "/") + ".py", handler.__name__)  # type: ignore[union-attr]
    read = {function for function, name in _ASKS_THE_RULES.items() if name == op.name}
    assert where in read, op.name
    while more := {f for f, callers in _FINDS_IT_FOR.items() if callers & read} - read:
        read |= more
    reviewed = {*_ONLY_REFUSES_THERE, *_READS_THE_ROW_THERE}
    sources = [inspect.getsource(_function_of(f)) for f in sorted(read - reviewed)]
    notes = (*_FINDS_THE_NAMESPACE, *_NOTES_FOR_THE_LOOKUPS, "note_row_namespace")
    calls: list[ast.Call] = []
    for source in sources:
        for node in ast.walk(ast.parse(textwrap.dedent(source))):
            if not isinstance(node, ast.Call):
                continue
            files_row = any(
                keyword.arg == "files_row"
                and not (isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
                for keyword in node.keywords
            )
            if _called(node) in notes or files_row:
                calls.append(node)
    return calls


def _notes_at_another_role(op: Operation) -> list[str]:
    """The calls `_checks_of_the_rows_namespace` counts for `op` that name no role or
    another than the op's own, as source. A call names the roles it writes out: a lookup
    left to its default role names none, and neither does a call of `note_row_namespace`,
    whose check this file does not read. Whoever adds one decides how it is held to the
    op's role."""
    return [
        ast.unparse(call)
        for call in _checks_of_the_rows_namespace(op)
        if {
            node.attr
            for node in ast.walk(call)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in ("Role", "_Role")
        }
        != {op.required_role.name}
    ]


def test_every_op_by_id_that_stores_an_answer_notes_the_rows_namespace() -> None:
    """Fails when the ops addressed by a row's id that keep a stored answer are not these
    seven; when the handler of one finds the row's namespace by no call that notes it
    (`_checks_of_the_rows_namespace`), or by one that names no role or another than the
    op's own, which is the role a repeat is checked at; or when one is served to a token
    narrowed below the namespace. A lookup that only refuses the call
    (`_ONLY_REFUSES_THERE`) asks a role of its own and is left out: no stored answer
    records its namespace as the row's. A lookup for a call its caller need only read the
    row to make (`_READS_THE_ROW_THERE`) asks viewer and is left out too: its caller
    answers nothing on that role alone. `memory.instructions_sync`, `credentials.list` and
    `delegation.revoke` admit their caller by their handler's own checks, on several
    namespaces or on none, and note no single namespace a repeat could be checked on, so
    they keep no stored answer. `assistant.feedback.submit` notes the answer's home
    namespace for a caller who reads it, but admits the answer's asker and audience on
    none, so it keeps none either. `assistant.feedback.close` notes the answer's home
    namespace at admin, its own role; the reach its label's note asks is recorded with the
    answer and asked again before a repeat is served. `memory.publish_request` and
    `memory.publish_decline` admit only a person's own call, which no check of a namespace
    tells from another call of the same person, so they keep none. Whoever adds an op
    addressed by a row's id that stores an answer decides what its repeat is checked on."""
    keeps = [
        op
        for op in ALL_OPERATIONS
        if op.row_scoped and op.idempotent and not op.read_only and op.replays
    ]
    assert sorted(op.name for op in keeps) == [
        "assistant.feedback.close",
        "blacklist.remove",
        "decision.review",
        "memory.apply_everywhere",
        "memory.redact",
        "memory.update_by_id",
        "memory.verify",
    ]
    for op in keeps:
        assert _checks_of_the_rows_namespace(op), op.name
        assert _notes_at_another_role(op) == [], op.name
        assert not honours_read_scope(op.name), op.name
    for name in (
        "memory.instructions_sync",
        "credentials.list",
        "delegation.revoke",
        "assistant.feedback.submit",
        "memory.publish_request",
        "memory.publish_decline",
    ):
        unkept = OPERATIONS_BY_NAME[name]
        assert (unkept.row_scoped, unkept.idempotent, unkept.replays) == (True, True, False), name


# The functions of `decision.review` a note is planted in below, each with its module: the
# handler, and the finder of the collection a per-item decision is reviewed through.
_PLANTED_IN = {"handle_decision_review": decision_review, "collection_of_id": decision_mirror}
# The calls planted: the function called, and what the call passes after its arguments. A
# check counts for the `files_row` it passes: `True`, one handed on, or one computed.
_PLANTED_NOTES = [
    *((called, "") for called in (*_FINDS_THE_NAMESPACE, *_NOTES_FOR_THE_LOOKUPS)),
    ("note_row_namespace", ""),
    ("row_in_scope", ", files_row=True"),
    ("row_in_scope", ", files_row=files_row"),
    ("row_in_scope", ", files_row=memory_id == held"),
]


@pytest.mark.parametrize("function", _PLANTED_IN)
@pytest.mark.parametrize("arguments", ["org, memory_id, Role.WRITER", "org, memory_id"])
@pytest.mark.parametrize(("called", "passes"), _PLANTED_NOTES)
def test_a_note_that_names_another_role_or_none_is_listed(
    called: str,
    passes: str,
    arguments: str,
    function: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `_notes_at_another_role` leaves out a call that notes the row's
    namespace in the handler of `decision.review`, whose own role is viewer, or in a
    finder of it, and names writer or no role: of a lookup, of a function the lookups
    answer through, of `note_row_namespace` itself, or of a check that passes `files_row`
    as `True`, hands one on or computes one. The case above would pass that function. The
    stand-in takes the place of the function `_PLANTED_IN` names."""
    call = f"{called}({arguments}{passes})"
    planted = tmp_path / "planted.py"
    planted.write_text(f"async def {function}(org, memory_id):\n    return await {call}\n")
    monkeypatch.setattr(_PLANTED_IN[function], function, runpy.run_path(str(planted))[function])
    review = OPERATIONS_BY_NAME["decision.review"]
    assert review.required_role is Role.VIEWER
    assert call in _notes_at_another_role(review)


@pytest.mark.parametrize("arguments", ["org, memory_id, Role.WRITER", "org, memory_id"])
def test_a_check_written_files_row_false_is_not_listed(
    arguments: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `_notes_at_another_role` lists a check in the handler of
    `decision.review` that writes `files_row=False` out, at writer or with no role: such a
    check files no note of the row's namespace (`authz.row_in_scope`), so no stored answer
    records that namespace as the row's and the case has no role to hold the check to. The
    same check written `files_row=True` beside it is listed: the stand-in is read."""
    unfiled, filed = (f"row_in_scope({arguments}, files_row={flag})" for flag in (False, True))
    planted = tmp_path / "planted.py"
    planted.write_text(
        "async def handle_decision_review(org, memory_id):\n"
        f"    await {unfiled}\n    return await {filed}\n"
    )
    stand_in = runpy.run_path(str(planted))["handle_decision_review"]
    monkeypatch.setattr(decision_review, "handle_decision_review", stand_in)
    review = OPERATIONS_BY_NAME["decision.review"]
    assert review.required_role is Role.VIEWER
    listed = _notes_at_another_role(review)
    assert filed in listed
    assert unfiled not in listed


def _awaits(statement: ast.stmt, name: str) -> bool:
    """Whether `statement` is a bare `await` of a call to the function `name`."""
    awaited = statement.value if isinstance(statement, ast.Expr) else None
    call = awaited.value if isinstance(awaited, ast.Await) else None
    return isinstance(call, ast.Call) and _called(call) == name


def _calls(tree: ast.AST, name: str) -> int:
    """How many calls to the function `name` the parsed source `tree` holds."""
    return sum(isinstance(node, ast.Call) and _called(node) == name for node in ast.walk(tree))


def test_a_lookup_that_only_refuses_leaves_a_stored_answer_no_namespace() -> None:
    """Fails when a function of `_ONLY_REFUSES_THERE` returns a value, which could hand
    its caller the namespace it looked up at another role than the op's own; when a
    function that calls it does so anywhere but in a bare `await` whose next statement
    answers through the function named beside it; or when that function does not drop
    the noted namespace as a statement of its own, so that a stored answer would record
    it as the row's for a caller admitted there below the op's role."""
    for (file, finder), answer in _ONLY_REFUSES_THERE.items():
        found = ast.parse(textwrap.dedent(inspect.getsource(_function_of((file, finder)))))
        returned = [node.value for node in ast.walk(found) if isinstance(node, ast.Return)]
        assert all(value is None for value in returned), finder
        for where in _FINDS_IT_FOR[(file, finder)]:
            tree = ast.parse(textwrap.dedent(inspect.getsource(_function_of(where))))
            follows = [
                ast.unparse(block[at + 1]) if at + 1 < len(block) else ""
                for node in ast.walk(tree)
                for block in (getattr(node, "body", None), getattr(node, "orelse", None))
                if isinstance(block, list)
                for at, statement in enumerate(block)
                if _awaits(statement, finder)
            ]
            assert follows and len(follows) == _calls(tree, finder), (where, follows)
            assert set(follows) == {f"return {answer}()"}, (where, follows)
            answered = ast.parse(
                textwrap.dedent(inspect.getsource(_function_of((where[0], answer))))
            ).body[0]
            assert isinstance(answered, (ast.FunctionDef, ast.AsyncFunctionDef)), where
            statements = [ast.unparse(statement) for statement in answered.body]
            assert "request_work.drop_row_namespace()" in statements, (where, answer)


def test_a_lookup_as_a_viewer_is_answered_past_the_ops_role_or_as_for_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a function that calls a finder of `_READS_THE_ROW_THERE` returns
    before its own statement that awaits the check named beside the finder, other than
    right after it drops the noted namespace, which is the answer for an id no namespace
    holds; or when that check passes a caller who does not hold the op's role on the
    namespace it is asked for, or asks another role there: the call would be answered
    on the role the lookup asked, below the op's own."""
    asked: list[tuple[str, Role]] = []

    async def row_in_scope(org: str, namespace: str, role: Role, **kw: Any) -> bool:
        asked.append((namespace, role))
        return False

    async def ready() -> bool:
        return True

    async def may_disclose(org: str, items: Any, *, decision: bool = False) -> bool:
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(disclosure.labels, "per_item_ready", ready)
    monkeypatch.setattr(disclosure, "person_session", lambda: True)
    monkeypatch.setattr(disclosure, "may_disclose", may_disclose)
    for (file, finder), check in _READS_THE_ROW_THERE.items():
        assert _function_of(check) is disclosure.decide  # the check this case calls
        for where in _FINDS_IT_FOR[(file, finder)]:
            (function,) = ast.parse(textwrap.dedent(inspect.getsource(_function_of(where)))).body
            assert isinstance(function, ast.AsyncFunctionDef), where
            # A statement of the function's own body, so every return below it follows it.
            (checked,) = [statement for statement in function.body if _calls(statement, check[1])]
            assert isinstance(checked, ast.Assign | ast.Expr), where
            # Awaited where it stands: a call left unawaited or behind a condition decides nothing.
            awaited = checked.value
            assert isinstance(awaited, ast.Await) and isinstance(awaited.value, ast.Call), where
            assert _called(awaited.value) == check[1], where
            before = [
                ast.unparse(block[at - 1]) if at else ""
                for node in ast.walk(function)
                for block in (getattr(node, name, None) for name in ("body", "orelse", "finalbody"))
                if isinstance(block, list)
                for at, statement in enumerate(block)
                if isinstance(statement, ast.Return) and statement.lineno < checked.lineno
            ]
            assert set(before) <= {"request_work.drop_row_namespace()"}, (where, before)
            op = OPERATIONS_BY_NAME[_ASKS_THE_RULES[where]]
            subject = disclosure.Subject(
                op=op.name, org="o", target="n", items=(_ITEM,), memory_id=_MID, version=1
            )
            sent = Disclosure(target="n", disclose_items=[])
            with pytest.raises(AuthInsufficientError) as refused:
                asyncio.run(disclosure.decide(subject, sent, dry_run=True, preview_sha256=None))
            assert refused.value.extra["reason"] == "disclosure_not_allowed", where
            assert asked == [("n", op.required_role)], where
            asked.clear()


def _stored_with(op: Any, monkeypatch: pytest.MonkeyPatch, note: Any) -> list[str]:
    """The namespace each stored answer of one served keyed call to `op` records, where the
    handler's check noted `note`: a pair, None, or `...` for a call outside a request."""
    recorded: list[str] = []

    async def _store(**kw: Any) -> None:
        recorded.append(kw["row_namespace"])

    async def _call() -> None:
        if note is not ...:
            request_work.begin()
        if isinstance(note, tuple):
            request_work.note_row_namespace(*note)
        await post_rows.post_handler_rows(
            op,
            transport="http",
            request_id="r",
            org="o",
            namespace="-",
            agent="-",
            actor="human:x",
            input_obj=SimpleNamespace(model_dump=lambda mode: {"org": "o"}),
            elapsed_ms=1,
            response_body={"found": True},
            idem=(idempotency.Scope(key="k", org="o", subject="x"), "h"),
            replay_headers={},
        )

    monkeypatch.setattr(budgets, "effective_budget_ms", lambda op, b: b)
    monkeypatch.setattr(idempotency, "store", _store)
    asyncio.run(_call())
    return recorded


def test_a_note_of_another_org_stores_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a served keyed call to an op addressed by a row's id stores an answer
    though its handler noted a namespace of another org than the one the call is admitted
    in; when it records anything but the noted namespace, or `-` where none was noted; or
    when it records `-`, which a repeat is served on with no check, outside a request,
    where no note can be read, or for a noted name that is `-` or blank. An op that names
    its namespace records nothing, whatever a handler noted."""
    by_id = SimpleNamespace(
        name="memory.update_by_id",
        budget_p99_ms=10,
        audit=False,
        idempotent=True,
        row_scoped=True,
    )
    by_key = SimpleNamespace(**{**vars(by_id), "name": "memory.set", "row_scoped": False})
    assert _stored_with(by_id, monkeypatch, ("o", "n")) == ["n"]
    assert _stored_with(by_id, monkeypatch, None) == ["-"]
    assert _stored_with(by_id, monkeypatch, ("another", "n")) == []
    assert _stored_with(by_id, monkeypatch, ...) == [""]
    assert _stored_with(by_id, monkeypatch, ("o", "-")) == [""]
    assert _stored_with(by_id, monkeypatch, ("o", " n")) == [""]
    assert _stored_with(by_key, monkeypatch, ("o", "n")) == [""]
    assert _stored_with(by_key, monkeypatch, ("another", "n")) == [""]


@_TRANSPORTS
def test_an_op_that_names_its_namespace_records_its_handlers_check_and_no_row_namespace(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the stored answer of an op that names its namespace, which the role gate
    checks, records as the row's namespace one a check inside its handler noted: it
    records that check among the checks of its handler instead, so under a token that no
    longer names the noted namespace, with no grant there, the repeat runs the handler
    again, which answers."""
    key = f"key-{transport}"
    assert _answer(served, served.noting, _BY_KEY, transport, key) == (_FOUND, False)
    assert list(served.env.wired.recorded.values()) == [""]
    assert list(served.env.wired.checks.values()) == [{"home": "VIEWER"}]
    assert served.reach == ["home"]  # the handler's own check
    assert _answer(served, served.noting, _BY_KEY, transport, key) == (_FOUND, True)
    assert served.reach == ["home", "home"]  # the recorded check, asked again
    _sign_in(served.env, monkeypatch, dataclasses.replace(_token(), namespaces=("n", "sealed")))
    served.no_grant.add("home")
    assert _answer(served, served.noting, _BY_KEY, transport, key) == (_MISSING, False)
    # The recorded check, which refuses, then the handler's own.
    assert served.reach == ["home", "home", "home", "home"]
