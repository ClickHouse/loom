"""A stored answer is served to a repeat of its key while the caller holds each role the
first call's handler was admitted at on a namespace. Where one is not held the call runs
as one sent with no key: its handler answers, and the stored answer stays as it is.
A crawl source's operator check that refuses answers as the permit's other refusals do.
One that refused after a failed grant read answers a 503, retryable where the op asks it
before it writes (`require_operator`), and with `retryable` left to the op inside
`crawl_sources.private()`.

The cases run on the transports of `tests.unit.test_restricted_access_row_by_id`: probe
ops behind the real router and MCP dispatch, the real role gate, `gates.admitted` and
`authz.row_in_scope`; `blacklist.sweep`, `skill.fork` and `grants.accept_invite` run
there with their own handlers over stand-in stores, `namespace.join` with its own as far
as its label check, and `erasure.request` with its own, its saga (`begin_erasure`,
`run_saga`), the hold rollout check and the label detail being stand-ins. The grant read,
the classification, the label settings, the hold store and the idempotency store are
stand-ins. The token names `n`, `sealed` and `home` of org `o`; `n`, `sealed` and
`vault` are restricted."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import inspect
import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

import server.auth.context as auth_context
import server.identity.app.namespace_classification as nc
import server.observability.budgets as budgets
import tests.unit.test_restricted_access_row_by_id as by_id_cases
from server.auth import authz, namespace_labels, sharing, source_registration
from server.auth.directory import ClassificationUnavailable, directory
from server.auth.fail_closed import note_unreadable
from server.auth.jwt import AuthInfo, SigningAuthority
from server.core import grant_cache, idempotency, request_work
from server.core.diagnostics import private_work
from server.core.errors import classified
from server.erasure.api.erasure import ErasureRequestInput, ErasureRequestOutput
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import hold_waits, label_reach, speaker_saga
from server.erasure.domain.scopes import parse_speaker_scope
from server.identity.api.models import NamespaceJoinOutput
from server.identity.api.models_skills import SkillForkedFrom, SkillSaveOutput
from server.identity.app import invites as invites_app
from server.identity.app import namespace as namespace_app
from server.identity.app import namespace_membership, skill_fork
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.identity.domain import invites as invite_domain
from server.knowledge.app import crawl_authority, crawl_sources
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.app import blacklist as blacklist_app
from server.memory.app.blacklist_sweep import SweepResult
from server.operations import registry
from server.operations.base import Operation, Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tracker.app import sources as tracker_sources
from server.transport import gates, post_rows
from tests.unit.nesting_transports import probe
from tests.unit.test_replay_by_id_row_namespace import _answer, _key_refusal
from tests.unit.test_restricted_access_row_by_id import (
    _RESTRICTED,
    _SWEEP,
    _Env,
    _Out,
    _serve,
    _sign_in,
    _token,
)

_FOUND = {"found": True}
_MISSING = {"found": False}
_TRANSPORTS = pytest.mark.parametrize("transport", ["http", "mcp"])
_SERVER = Path(__file__).resolve().parents[2] / "server"
_AUTHZ = _SERVER / "auth" / "authz.py"
# Without the op's own audit row, which is written to a store.
_FORK = dataclasses.replace(OPERATIONS_BY_NAME["skill.fork"], audit=False)
_ACCEPT = dataclasses.replace(OPERATIONS_BY_NAME["grants.accept_invite"], audit=False)
# Without the op's own audit row, which is written to a store: `writes` keeps it an op
# whose answer is stored, as the audit row does.
_JOIN = dataclasses.replace(OPERATIONS_BY_NAME["namespace.join"], audit=False, writes=True)
_ERASE = dataclasses.replace(OPERATIONS_BY_NAME["erasure.request"], audit=False)
# A crawl source of `o`; `operates` asks for its current operator in the namespace it names.
_CRAWL = KnowledgeSource(
    org="o",
    namespace="n",
    name="drive",
    kind="gdrive",
    source_id="s-1",
    credential_mode="crawl",
    crawl_generation="g-1",
)


class _Asks(BaseModel):
    """Names the namespace the role gate checks; the handler asks `role` on `other`."""

    org: str = ""
    namespace: str
    agent: str = "-"
    other: str = "n"
    role: str = "VIEWER"


@dataclasses.dataclass
class _Served:
    env: _Env
    rows: list[Any]  # each ledger row a call left
    reach: list[tuple[str, str]]  # each (namespace, role) `authz.row_in_scope` was asked
    grants: dict[str, Role | None]  # the direct grant on a namespace, where it is not admin
    handled: list[str]  # the namespace each run of a probe handler asked
    asks: Operation  # a viewer op whose handler asks a role on another namespace
    writes: Operation  # the same handler behind a writer op
    registers: Operation  # the flags of `namespace.register`, and its admin check
    registered: dict[str, Any]  # the registry row `registers` finds under the name it asks
    operates: Operation  # a writer op whose handler asks for a crawl source's operator
    operates_once: Operation  # the same op, not idempotent, as `knowledge.source.remove` is
    # A writer op, not idempotent, that asks for a crawl source's operator inside its private
    # work (`crawl_sources.private()`), as a registration's add, update and rotate do.
    registers_crawl: Operation


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> _Served:
    rows: list[Any] = []
    reach: list[tuple[str, str]] = []
    grants: dict[str, Role | None] = {}
    handled: list[str] = []

    async def _asks(inp: Any) -> _Out:
        handled.append(inp.other)
        return _Out(found=await authz.row_in_scope("o", inp.other, Role[inp.role]))

    registered = {"classification": "standard", "tags": [], "owner_email": ""}

    async def _registers(inp: Any) -> _Out:
        handled.append(inp.other)
        await namespace_app.require_admin_of_existing(
            registered, "o", inp.other, "alice", visibility=None
        )
        return _Out()

    async def _operates(inp: Any) -> _Out:
        handled.append(inp.other)
        # Its refusal goes out as raised, as the crawl ops' does.
        await crawl_sources.require_operator(dataclasses.replace(_CRAWL, namespace=inp.other))
        return _Out()

    async def _registers_crawl(inp: Any) -> _Out:
        handled.append(inp.other)
        source = dataclasses.replace(_CRAWL, namespace=inp.other)
        async with crawl_sources.private():
            await source_registration.current_permit(crawl_authority.scope(source))
        return _Out()

    asks = probe("test.asks_elsewhere", _Asks, _Out, _asks)
    writes = dataclasses.replace(
        probe("test.writes_elsewhere", _Asks, _Out, _asks), required_role=Role.WRITER
    )
    registers = dataclasses.replace(
        probe("test.registers", _Asks, _Out, _registers), skip_namespace_authz=True
    )
    operates = dataclasses.replace(
        probe("test.operates_crawl", _Asks, _Out, _operates), required_role=Role.WRITER
    )
    operates_once = dataclasses.replace(operates, name="test.operates_crawl_once", idempotent=False)
    registers_crawl = dataclasses.replace(
        operates, name="test.registers_crawl", handler=_registers_crawl, idempotent=False
    )
    also = [
        asks,
        writes,
        registers,
        operates,
        operates_once,
        registers_crawl,
        _FORK,
        _ACCEPT,
        _JOIN,
        _ERASE,
    ]
    env = _serve(monkeypatch, rows=rows, also=also)

    async def _grant(_org: str, namespace: str, _subject: str) -> Role | None:
        return grants.get(namespace, Role.ADMIN)

    row_in_scope = authz.row_in_scope

    async def _row_in_scope(
        org: str, namespace: str, role: Role = Role.VIEWER, *args: Any, **kw: Any
    ) -> bool:
        reach.append((namespace, role.name))
        return await row_in_scope(org, namespace, role, *args, **kw)

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    for op in (asks, writes, registers, operates, operates_once, registers_crawl):
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return _Served(
        env,
        rows,
        reach,
        grants,
        handled,
        asks,
        writes,
        registers,
        registered,
        operates,
        operates_once,
        registers_crawl,
    )


def _the_grant_is_gone(served: _Served, _monkeypatch: pytest.MonkeyPatch, namespace: str) -> None:
    served.grants[namespace] = None


def _the_token_no_longer_names_it(
    served: _Served, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    kept = tuple(ns for ns in served.env.wired.auth.namespaces if ns != namespace)
    _sign_in(served.env, monkeypatch, dataclasses.replace(served.env.wired.auth, namespaces=kept))


def _it_is_restricted_since(
    served: _Served, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    monkeypatch.setattr(by_id_cases, "_RESTRICTED", (*_RESTRICTED, namespace))
    served.grants[namespace] = None


_LOSSES = pytest.mark.parametrize(
    ("gated", "other", "lost"),
    [
        ("home", "n", _the_grant_is_gone),
        ("home", "n", _the_token_no_longer_names_it),
        ("n", "home", _it_is_restricted_since),
    ],
)


@_TRANSPORTS
@_LOSSES
def test_a_repeat_whose_caller_lost_a_namespace_its_handler_checked_runs_as_with_no_key(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    gated: str,
    other: str,
    lost: Any,
    transport: str,
) -> None:
    """Fails when a keyed call whose handler asked viewer on another namespace than the
    one the role gate checked is answered the stored body, or the replay marker, after
    the caller's direct grant there is gone, its token stopped naming it, or it became
    restricted with no direct grant: when the repeat runs no handler, is answered
    otherwise than the same call with no key, changes the stored answer, or files its
    ledger row outside the namespace the gate checked."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": gated, "other": other}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{other: "VIEWER"}]
    lost(served, monkeypatch, other)
    stored, runs, rows = dict(served.env.wired.stored), len(served.handled), len(served.rows)
    assert _answer(served, served.asks, body, transport, key) == (_MISSING, False)
    assert served.handled[runs:] == [other]
    (row,) = served.rows[rows:]
    assert (row.success, row.org, row.namespace) == (True, "o", gated)
    assert served.env.wired.stored == stored
    assert list(served.env.wired.checks.values()) == [{other: "VIEWER"}]
    assert _answer(served, served.asks, body, transport) == (_MISSING, False)


def _status(served: _Served, op: Operation, body: dict[str, Any], transport: str, key: str) -> Any:
    """What a call is answered: its status and code where it is refused, else its body
    and whether it is marked a replay."""
    nc._cache.clear()
    if transport == "http":
        response = served.env.wired.post(op, body, key)
        if response.status_code != 200:
            return response.status_code, response.json()["detail"]["code"]
        return response.json(), response.headers.get("X-Idempotent-Replay") == "true"
    answer = served.env.wired.call(op, body, key)
    if answer["isError"]:
        return answer["structuredContent"]["code"]
    return answer["structuredContent"], answer.get("_meta") == {"idempotentReplay": True}


def test_a_sweep_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `blacklist.sweep` with a pattern of another namespace than the one the
    call names, repeated with its key by a caller whose grant on the pattern's namespace
    is gone, is answered the stored counts or the replay marker: its handler answers 404,
    as for a pattern id nobody holds, sweeps nothing and stores nothing. The op is served
    over HTTP alone."""
    swept: list[str] = []

    async def _pattern(pattern_id: str, **_: Any) -> dict[str, Any] | None:
        held = {"org": "o", "namespace": "n", "scope": "namespace"}
        return {**held, "pattern": "text", "pattern_type": "substring"} if pattern_id else None

    async def _sweep(*, namespace: str, pattern_id: str, **_: Any) -> SweepResult:
        swept.append(namespace)
        return SweepResult(pattern_id, 7, 7, False)

    monkeypatch.setattr(blacklist_app.blacklist_repo, "find_active_pattern", _pattern)
    monkeypatch.setattr("server.memory.app.blacklist_sweep.sweep_pattern", _sweep)
    _sign_in(served.env, monkeypatch, _token(role=Role.WRITER))
    body = {"org": "o", "namespace": "home", "pattern_id": "p1"}
    first, replayed = _status(served, _SWEEP, body, "http", "key")
    assert (first["matched"], first["tombstoned"], replayed) == (7, 7, False)
    assert list(served.env.wired.checks.values()) == [{"n": "WRITER"}]
    assert _status(served, _SWEEP, body, "http", "key") == (first, True)
    served.grants["n"] = None
    stored = dict(served.env.wired.stored)
    assert _status(served, _SWEEP, body, "http", "key") == (404, "NOT_FOUND")
    assert _status(served, _SWEEP, body, "http", "") == (404, "NOT_FOUND")
    assert (swept, served.env.wired.stored) == (["n"], stored)


@_TRANSPORTS
def test_a_fork_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when `skill.fork`, repeated with its key by a caller whose grant on the
    original's namespace is gone, is answered the stored `forked_from` or the replay
    marker: its handler answers 404, as for a skill that does not exist, and saves
    nothing."""
    saved: list[str] = []

    async def _original(inp: Any) -> tuple[SkillForkedFrom, list[tuple[str, str]]]:
        original = SkillForkedFrom(
            namespace=inp.from_namespace, name=inp.name, revision=3, content_sha256="h"
        )
        return original, [("SKILL.md", "text")]

    async def _save(_org: str, namespace: str, *_a: Any, **_k: Any) -> SkillSaveOutput:
        saved.append(namespace)
        return SkillSaveOutput(
            written=True, namespace=namespace, name="s", revision=1, content_sha256="h"
        )

    monkeypatch.setattr(skill_fork, "_original", _original)
    monkeypatch.setattr(skill_fork, "save_files", _save)
    _sign_in(served.env, monkeypatch, _token(role=Role.WRITER))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "from_namespace": "n", "name": "s"}
    first, replayed = _status(served, _FORK, body, transport, key)
    assert (first["forked_from"]["revision"], first["written"], replayed) == (3, True, False)
    assert list(served.env.wired.checks.values()) == [{"n": "VIEWER"}]
    assert _status(served, _FORK, body, transport, key) == (first, True)
    served.grants["n"] = None
    stored = dict(served.env.wired.stored)
    missing = (404, "RESOURCE_NOT_FOUND") if transport == "http" else "RESOURCE_NOT_FOUND"
    assert _status(served, _FORK, body, transport, key) == missing
    assert _status(served, _FORK, body, transport, "") == missing
    assert (saved, served.env.wired.stored) == (["home"], stored)


@_TRANSPORTS
def test_a_register_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a keyed call to an op with the flags of `namespace.register`, which
    names a namespace the role gate does not check and whose handler asks the op's own
    admin check on it, is answered the stored body after the caller's admin grant there
    is gone: its handler answers 403 AUTH_INSUFFICIENT, the answer of the same call with
    no key."""
    _sign_in(served.env, monkeypatch, _token(role=Role.ADMIN))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "n", "other": "n"}
    assert _status(served, served.registers, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{"n": "ADMIN"}]
    assert _status(served, served.registers, body, transport, key) == (_FOUND, True)
    served.grants["n"] = Role.WRITER
    refused = (403, "AUTH_INSUFFICIENT") if transport == "http" else "AUTH_INSUFFICIENT"
    runs = len(served.handled)
    assert _status(served, served.registers, body, transport, key) == refused
    assert _status(served, served.registers, body, transport, "") == refused
    assert served.handled[runs:] == ["n", "n"]


def _a_first_write_named_the_caller_owner(
    served: _Served, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """The registry row of `namespace` as a first write left it, naming the caller its
    owner, where nobody holds a grant: the row `registers` finds. The caller is a person
    on a token that does not name `namespace`."""
    row = {
        "namespace": namespace,
        "classification": "standard",
        "tags": [AUTO_REGISTER_TAG],
        "owner_email": "alice",
        "active": True,
    }

    async def _own_spelling(_org: str, subject: str) -> list[str]:
        return [subject]

    async def _held_by_others(_org: str, _asked: list[str], *_a: Any, **_k: Any) -> set[str]:
        return set()

    served.registered.update(row)
    served.grants[namespace] = None
    monkeypatch.setattr(namespace_app, "subject_aliases", _own_spelling)
    monkeypatch.setattr(namespace_app.grants_repo, "held_by_others", _held_by_others)
    _sign_in(served.env, monkeypatch, _token(person=True, role=Role.WRITER))


@_TRANSPORTS
def test_an_owners_completion_repeat_is_served_the_stored_answer(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a keyed completion of a registration by the owner a first write named
    is not served its stored answer on a repeat. The owner holds no role on the name (the
    gate refuses the same caller there at viewer and at writer), and what admits them
    is the row and the grants of others, which the answer does not record: a retry after
    a lost reply is answered as the call that landed and runs no handler, also when the
    completion handed the namespace to another owner, where the same call with no key
    is refused."""
    _a_first_write_named_the_caller_owner(served, monkeypatch, "owned")
    for role in ("VIEWER", "WRITER"):
        asked = {"org": "o", "namespace": "home", "other": "owned", "role": role}
        assert _answer(served, served.asks, asked, transport) == (_MISSING, False)
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "owned", "other": "owned"}
    assert _status(served, served.registers, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{}]
    runs = len(served.handled)
    assert _status(served, served.registers, body, transport, key) == (_FOUND, True)
    served.registered.update(tags=[], owner_email="bob")  # the completion named another owner
    assert _status(served, served.registers, body, transport, key) == (_FOUND, True)
    assert served.handled[runs:] == []
    refused = (403, "AUTH_INSUFFICIENT") if transport == "http" else "AUTH_INSUFFICIENT"
    assert _status(served, served.registers, body, transport, "") == refused


@_TRANSPORTS
def test_an_accept_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when `grants.accept_invite`, repeated with its key, is answered a stored body
    or the replay marker: its handler answers each call, with the role the accepter holds
    then and with 404 once that grant is gone, as the same call with no key, and no answer
    is stored."""
    secret = "the-links-secret"
    link = invite_domain.Invite(
        org="o",
        namespace="home",
        invite_id=invite_domain.invite_id(secret),
        email="alice@example.com",
        role="writer",
        created_by="ann",
        created_at=datetime.now(UTC),
        expires_at=int(time.time()) + 3600,
    )
    links = {link.invite_id: link}
    granted: list[str] = []  # the role the accepter holds on the namespace, once granted
    read_now: list[str] = []  # each read of the accepter's grant by a repeat

    async def _get(_org: str, _namespace: str, invite_id: str, **_: Any) -> Any:
        return links.get(invite_id)

    async def _put(invite: invite_domain.Invite, **_: Any) -> None:
        links[invite.invite_id] = invite

    @contextlib.asynccontextmanager
    async def _claimed(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield

    async def _kind(*_a: Any, **_k: Any) -> str:
        return "memory"

    async def _stands(*_a: Any, **_k: Any) -> bool:
        return True

    async def _grant(_invite: Any, role: str, _subject: str) -> str:
        granted.append(role)
        return role

    async def _grant_now(_invite: Any, subject: str) -> Any:
        read_now.append(subject)
        return SimpleNamespace(role=granted[-1]) if granted else None

    monkeypatch.setattr(invites_app.invites_repo, "get", _get)
    monkeypatch.setattr(invites_app.invites_repo, "put", _put)
    monkeypatch.setattr(invites_app, "invite_change", _claimed)
    monkeypatch.setattr(invites_app.namespaces_repo, "active_kind", _kind)
    monkeypatch.setattr(invites_app, "_maker_stands", _stands)
    monkeypatch.setattr(invites_app, "_grant", _grant)
    monkeypatch.setattr(invites_app, "_grant_now", _grant_now)
    _sign_in(served.env, monkeypatch, _token(person=True))
    body = {"org": "o", "namespace": "home", "secret": secret}
    accepted = {"namespace": "home", "role": "writer", "kind": "memory"}
    key = f"key-{transport}"
    assert _status(served, _ACCEPT, body, transport, key) == (accepted, False)
    assert (granted, read_now) == (["writer"], [])
    assert _status(served, _ACCEPT, body, transport, key) == (accepted, False)
    assert (granted, read_now) == (["writer"], ["alice"])
    granted.clear()
    gone = (404, "RESOURCE_NOT_FOUND") if transport == "http" else "RESOURCE_NOT_FOUND"
    assert _status(served, _ACCEPT, body, transport, key) == gone
    assert _status(served, _ACCEPT, body, transport, "") == gone
    assert served.env.wired.stored == {}


@_TRANSPORTS
def test_a_served_repeat_asks_each_recorded_check_and_runs_no_handler(
    served: _Served, transport: str
) -> None:
    """Fails when the repeat of a keyed call, by a caller who holds what the first call's
    handler asked, is not the stored body with the replay marker; when it runs a handler
    or asks another check than the recorded one; or when it leaves another
    restricted-access row than the role gate's for the namespace the call names, or a
    ledger row filed elsewhere: the namespace only the handler checked gets neither."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "sealed", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    (first,) = served.env.audit
    assert (first["namespace"], first["op"]) == ("sealed", served.asks.name)
    runs, reach, rows = len(served.handled), len(served.reach), len(served.rows)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, True)
    assert served.handled[runs:] == []
    assert served.reach[reach:] == [("n", "VIEWER")]
    assert served.env.audit == [first, first]
    (row,) = served.rows[rows:]
    assert (row.success, row.org, row.namespace) == (True, "o", "sealed")


@_TRANSPORTS
def test_a_check_the_role_gate_asks_again_is_not_recorded(served: _Served, transport: str) -> None:
    """Fails when a handler's check of the namespace the role gate checked, at the op's
    role, is recorded with the stored answer, or is asked again at the repeat: the role
    gate asks it before the stored answer is read."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "n", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{}]
    reach = len(served.reach)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, True)
    assert served.reach[reach:] == []


@_TRANSPORTS
def test_a_higher_role_on_the_gates_namespace_is_recorded(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the stored answer of a writer op whose handler asked admin on the
    namespace the role gate checked is served to a caller whose grant there was lowered
    to writer, which the role gate still admits: the repeat runs and its handler
    answers."""
    _sign_in(served.env, monkeypatch, _token(role=Role.ADMIN))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "n", "other": "n", "role": "ADMIN"}
    assert _answer(served, served.writes, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{"n": "ADMIN"}]
    assert _answer(served, served.writes, body, transport, key) == (_FOUND, True)
    served.grants["n"] = Role.WRITER
    runs = len(served.handled)
    assert _answer(served, served.writes, body, transport, key) == (_MISSING, False)
    assert served.handled[runs:] == ["n"]


def _a_crawl_operator(served: _Served, monkeypatch: pytest.MonkeyPatch) -> None:
    """Signs in an org admin of `o` whose permit (`source_registration.current_permit`)
    passes every step before the role law; the role law (`authz._check_caller`) runs as
    in service and reads the direct grant of `served.grants`."""

    async def _yes(*_a: Any, **_k: Any) -> bool:
        return True

    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _canonical(_org: str, subject: str) -> str:
        return subject

    async def _spellings(_org: str, subject: str) -> list[str]:
        return [subject]

    async def _reader(_org: str, subject: str) -> Any:
        return SimpleNamespace(subject=subject, emails=())

    monkeypatch.setattr(SigningAuthority, "current", lambda _self: True)
    monkeypatch.setattr(source_registration.cell, "gate_reason", lambda: None)
    monkeypatch.setattr(source_registration.tenancy, "is_held", _yes)
    monkeypatch.setattr(source_registration.tenancy, "check_registry", _none)
    monkeypatch.setattr(source_registration.Approval, "_revocations", _none)
    monkeypatch.setattr(source_registration.aliases, "canonical_subject", _canonical)
    monkeypatch.setattr(source_registration.aliases, "verified_spellings", _spellings)
    monkeypatch.setattr(source_registration, "resolve_reader", _reader)
    monkeypatch.setattr(source_registration.scim, "any_deactivated", _no)
    # The mirror mark owes a ledger row the request tail commits, which these transports
    # do not serve under; the stored answer and its repeat do not read it.
    monkeypatch.setattr(request_work, "mark_mirrored", lambda: True)
    token = dataclasses.replace(
        _token(role=Role.ORG_ADMIN),
        issued_at=int(time.time()) - 10,
        signing_authority=SigningAuthority("issuer", "kid", "RS256", "fingerprint"),
    )
    _sign_in(served.env, monkeypatch, token)


def _refused(
    served: _Served, op: Operation, body: dict[str, Any], transport: str, key: str = ""
) -> tuple[str, bool, Any]:
    """The code, whether it is retryable and its `retry_after_s` (None where it has none)
    of a refused call, sent to `op` over `transport`: on MCP a 4xx is a tool result marked
    an error, and a 5xx a JSON-RPC error that carries the body HTTP answers. Fails on a
    call that is not refused."""
    nc._cache.clear()
    if transport == "http":
        response = served.env.wired.post(op, body, key)
        assert response.status_code != 200, response.text
        detail = response.json()["detail"]
    elif "error" in (frame := served.env.wired.frame(op, body, key)):
        detail = frame["error"]["data"]
    else:
        assert frame["result"]["isError"], frame
        detail = frame["result"]["structuredContent"]
    detail = classified(detail, int(detail.get("status") or 0))
    return detail["code"], detail["retryable"], detail.get("retry_after_s")


def _a_delegated_crawl_operator(served: _Served, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_a_crawl_operator` on a token `ann` delegated, whose account is active: the role
    law reads her grant (`authz.creator_grant`) on any namespace, restricted or open."""

    async def _active(_org: str, _creator: str) -> bool:
        return True

    _a_crawl_operator(served, monkeypatch)
    monkeypatch.setattr("server.auth.delegation.creator_account_active", _active)
    _sign_in(served.env, monkeypatch, dataclasses.replace(served.env.wired.auth, creator="ann"))


def _unread_on(namespace: str) -> Any:
    """A grant read that fails on `namespace`, as `grant_role_for` answers one: it notes
    the failure (`fail_closed.note_unreadable`) and reads no grant. Admin elsewhere."""

    async def _grant(_org: str, asked: str, _subject: str) -> Role | None:
        if asked == namespace:
            note_unreadable()
            return None
        return Role.ADMIN

    return _grant


_NOT_AN_OPERATOR = ("CREDENTIAL_REFUSED", False, None)


@_TRANSPORTS
@pytest.mark.parametrize("gated", ["n", "home"])
def test_a_crawl_operators_admin_is_recorded(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str, gated: str
) -> None:
    """Fails when the stored answer of a writer op whose handler admits the caller as a
    crawl source's operator (`crawl_sources.require_operator`, whose permit asks admin on
    the source's namespace `n`) records another check than admin there, on the namespace
    the role gate checked or on another, or is served to the same caller after its direct
    grant on `n` was lowered to writer, which the role gate still admits: the repeat runs
    and its handler refuses, CREDENTIAL_REFUSED as the same call with no key, and stores
    nothing."""
    _a_crawl_operator(served, monkeypatch)
    key = f"key-{transport}"
    body = {"org": "o", "namespace": gated, "other": "n"}
    assert _answer(served, served.operates, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{"n": "ADMIN"}]
    assert _answer(served, served.operates, body, transport, key) == (_FOUND, True)
    served.grants["n"] = Role.WRITER
    stored, runs = dict(served.env.wired.stored), len(served.handled)
    assert _refused(served, served.operates, body, transport, key) == _NOT_AN_OPERATOR
    assert _refused(served, served.operates, body, transport) == _NOT_AN_OPERATOR
    assert served.handled[runs:] == ["n", "n"]
    assert served.env.wired.stored == stored


@_TRANSPORTS
def test_a_crawl_permit_whose_creator_holds_writer_is_answered_as_a_refused_credential(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a delegated token whose creator holds writer on an open namespace, which
    the crawl permit's role law (`authz._check_caller` at admin, through the creator's
    grant) refuses with a plain PermissionError, is answered other than the permit's
    other refusals (CREDENTIAL_REFUSED, not retryable): a 500 INTERNAL_ERROR, say."""
    _a_delegated_crawl_operator(served, monkeypatch)
    served.grants["home"] = Role.WRITER
    body = {"org": "o", "namespace": "n", "other": "home"}
    assert _refused(served, served.operates, body, transport) == _NOT_AN_OPERATOR
    assert served.handled == ["home"]


_UNREAD = ("BACKEND_UNAVAILABLE", True, 1)


@_TRANSPORTS
@pytest.mark.parametrize(
    ("delegated", "gated", "other"), [(False, "home", "n"), (True, "n", "home")]
)
def test_a_crawl_permit_refused_after_a_failed_grant_read_is_answered_retryably(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    delegated: bool,
    gated: str,
    other: str,
) -> None:
    """Fails when a crawl permit whose role law refused because a grant read it needed
    failed (`_unread_on`) is answered as a settled refusal of the credential, or as a
    500: the caller's direct grant on a restricted namespace, or on an open one the grant
    of the person who created the caller's delegated token (`authz.creator_grant`). It
    answers 503 BACKEND_UNAVAILABLE, retryable with a wait, as the crawl's other standing
    reads that failed do, and a keyed call stores nothing, so a resend runs its handler."""
    if delegated:
        _a_delegated_crawl_operator(served, monkeypatch)
    else:
        _a_crawl_operator(served, monkeypatch)
    monkeypatch.setattr(authz, "grant_role_for", _unread_on(other))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": gated, "other": other}
    assert _refused(served, served.operates, body, transport, key) == _UNREAD
    assert _refused(served, served.operates, body, transport, key) == _UNREAD
    assert served.handled == [other, other]
    assert served.env.wired.stored == {}


@_TRANSPORTS
def test_a_crawl_permit_refused_after_a_failed_read_is_retryable_on_an_op_not_idempotent(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the 503 of a crawl permit refused after a failed grant read is answered
    `retryable: false` by an op that is not idempotent, as `knowledge.source.remove` and
    `exclude` are (`errors.handler_failure_detail`): every caller of
    `crawl_sources.require_operator` asks it before it writes, so a resend is safe."""
    _a_crawl_operator(served, monkeypatch)
    monkeypatch.setattr(authz, "grant_role_for", _unread_on("n"))
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _refused(served, served.operates_once, body, transport) == _UNREAD
    assert served.handled == ["n"]


@_TRANSPORTS
def test_a_registrations_permit_refused_after_a_failed_read_is_not_marked_retryable(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the 503 of a crawl permit refused after a failed grant read inside a
    crawl op's private work (`crawl_sources.private()`, where a registration's add,
    update and rotate ask it) is answered `retryable: true` by an op that is not
    idempotent: a registration's commit asks the permit again after its writes, so the
    op's own class decides, as for a provider failure."""
    _a_crawl_operator(served, monkeypatch)
    monkeypatch.setattr(authz, "grant_role_for", _unread_on("n"))
    body = {"org": "o", "namespace": "home", "other": "n"}
    refused = ("BACKEND_UNAVAILABLE", False, 1)
    assert _refused(served, served.registers_crawl, body, transport) == refused
    assert served.handled == ["n"]


def _labelled(monkeypatch: pytest.MonkeyPatch, labels: dict[str, list[str]]) -> None:
    """The label settings of `o`: each namespace of `labels` carries a default label that
    names its namespaces."""

    async def _state(_org: str) -> Any:
        rows = [{"namespace": ns, "default_label": names} for ns, names in labels.items()]
        return namespace_labels._state_of(rows)

    monkeypatch.setattr(namespace_labels, "_state", _state)


def _a_join_files_a_request(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The steps of `namespace.join` after its label check, as stand-ins: the caller holds
    no row on the namespace, and a join files a request for viewer that waits on `ann`.
    The list it answers takes the namespace of each join that got past the label check."""
    joined: list[str] = []

    async def _no_rows(*_a: Any, **_k: Any) -> list[Any]:
        return []

    @contextlib.asynccontextmanager
    async def _claimed(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield

    async def _join(
        inp: Any, _subject: str, _others: Any
    ) -> tuple[NamespaceJoinOutput, None, None]:
        joined.append(inp.namespace)
        filed = NamespaceJoinOutput(
            joined=False,
            namespace=inp.namespace,
            role="viewer",
            status="pending",
            requested_role="viewer",
            pending_admins=["ann"],
            joined_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        return filed, None, None

    monkeypatch.setattr(namespace_membership, "_caller_rows", _no_rows)
    monkeypatch.setattr(namespace_membership, "grant_change", _claimed)
    monkeypatch.setattr(namespace_membership, "_join", _join)
    return joined


_LABEL_LOSSES = pytest.mark.parametrize(
    ("label", "lost"),
    [
        ("n", _the_grant_is_gone),
        ("n", _the_token_no_longer_names_it),
        ("home", _it_is_restricted_since),
    ],
)


@_TRANSPORTS
@_LABEL_LOSSES
def test_a_joins_label_reads_are_recorded(
    served: _Served, monkeypatch: pytest.MonkeyPatch, label: str, lost: Any, transport: str
) -> None:
    """Fails when the stored answer of `namespace.join` on a namespace whose default label
    names `label` records no viewer check on `label`, or is served to the same caller
    after it stopped reading `label` (its direct grant is gone, its token stopped naming
    it, or it became restricted with no direct grant): the repeat runs and its handler
    answers as for a name that does not exist, as the same call with no key, and the
    stored answer stays as it is. The answer names the namespace's admins and the
    caller's request there, which the label hides from a caller who does not hold it."""
    _labelled(monkeypatch, {"lobby": [label]})
    joined = _a_join_files_a_request(monkeypatch)
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "lobby"}
    first, replayed = _status(served, _JOIN, body, transport, key)
    assert (first["status"], first["pending_admins"], replayed) == ("pending", ["ann"], False)
    assert list(served.env.wired.checks.values()) == [{label: "VIEWER"}]
    assert _status(served, _JOIN, body, transport, key) == (first, True)
    lost(served, monkeypatch, label)
    stored = dict(served.env.wired.stored)
    missing = (404, "RESOURCE_NOT_FOUND") if transport == "http" else "RESOURCE_NOT_FOUND"
    assert _status(served, _JOIN, body, transport, key) == missing
    assert _status(served, _JOIN, body, transport, "") == missing
    assert (joined, served.env.wired.stored) == (["lobby"], stored)


def _sagas_start(served: _Served, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The steps of `erasure.request` after its checks, as stand-ins: no legal hold waits,
    every replica takes a session scope (`require_session_rollout`), each saga registers and
    completes at once with nothing to erase, and the hold store holds no row. The hold read
    runs as in service: its org-wide scope records viewer on each namespace the token names
    that the gate admits, from a grant map that holds `served.grants`. The list it answers
    takes the scope of each saga started."""
    started: list[str] = []

    async def _no_wait(*_a: Any) -> None:
        return None

    async def _no_detail(*_a: Any) -> str:
        return ""

    async def _begin(inp: ErasureRequestInput, *, detail: str) -> tuple[Any, ...]:
        started.append(inp.scope_value)
        return inp, {}, f"er-{len(started)}", datetime(2026, 1, 1, tzinfo=UTC)

    async def _run(*, erasure_id: str, requested_at: datetime, **_k: Any) -> ErasureRequestOutput:
        return ErasureRequestOutput(
            erasure_id=erasure_id, status="completed", steps=[], requested_at=requested_at
        )

    async def _no_rows(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _all_shown(names: Any, *_a: Any, **_k: Any) -> set[str]:
        return set(names)

    monkeypatch.setattr(hold_waits, "require_holds_rollout", _no_wait)
    monkeypatch.setattr(erasure_handlers, "require_session_rollout", _no_wait)
    monkeypatch.setattr(label_reach, "plan_detail", _no_detail)
    monkeypatch.setattr(erasure_handlers, "begin_erasure", _begin)
    monkeypatch.setattr(erasure_handlers, "run_saga", _run)
    monkeypatch.setattr(hold_waits.store, "hold_counts", _no_rows)
    monkeypatch.setattr(hold_waits.store, "visible_namespaces", _all_shown)
    monkeypatch.setattr(hold_waits.store, "waiting_rows_held_otherwise", _no_rows)
    _grant_maps_hold(served, monkeypatch)
    return started


def _grant_maps_hold(served: _Served, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every subject's grant map holds `served.grants`, and admin on each restricted
    namespace that names no grant there."""

    async def _grant_map(_org: str, _subject: str) -> grant_cache.GrantMap:
        named = {*by_id_cases._RESTRICTED, *served.grants}
        roles = {ns: served.grants.get(ns, Role.ADMIN) for ns in named}
        ranks = {ns: grant_rank(role.name.lower()) for ns, role in roles.items() if role}
        return grant_cache.GrantMap(ranks=ranks)

    monkeypatch.setattr(grant_cache, "grant_map", _grant_map)


def _an_org_admin(
    served: _Served, monkeypatch: pytest.MonkeyPatch, claims: tuple[str, ...]
) -> None:
    """Signs in an org admin of `o` whose token names `claims`."""
    token = dataclasses.replace(_token(person=True, role=Role.ORG_ADMIN), namespaces=claims)
    _sign_in(served.env, monkeypatch, token)


def _an_org_admin_erases(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    names: list[str],
    claims: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The body of an erasure of `names` as a namespace list by an org admin of `o` whose
    token names `claims` and that holds no grant on any of `names`: `erasure.request` asks
    the org-wide view's check of each (`_refuse_hidden_namespace`), and the org admin's own
    reach admits each there at viewer but a collection, which the view erases unread."""
    _an_org_admin(served, monkeypatch, claims)
    served.grants.update(dict.fromkeys(names))
    value = json.dumps(names)
    return {"org": "o", "scope_type": "namespace_list", "scope_value": value, "requester": "a"}


def _erased(served: _Served, body: dict[str, Any], key: str) -> Any:
    """What `erasure.request` answers over HTTP, the one transport that serves an erasure
    of a namespace or a namespace list."""
    return _status(served, _ERASE, body, "http", key)


_UNKNOWN = (404, "NAMESPACE_NOT_FOUND")


def _holds_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hold store cannot be read: the erasure answers without its hold fields, and its
    hold read records no check."""

    async def _unread(*_a: Any, **_k: Any) -> list[Any]:
        raise RuntimeError("the hold store is down")

    monkeypatch.setattr(hold_waits.store, "hold_counts", _unread)


@pytest.mark.parametrize(
    ("label", "claims", "lost", "holds_read"),
    [
        ("n", ("n",), _the_grant_is_gone, True),
        ("n", ("n",), _the_grant_is_gone, False),
        ("n", ("n",), _the_token_no_longer_names_it, True),
        ("n", ("n",), _the_token_no_longer_names_it, False),
        ("team", (), _it_is_restricted_since, True),
    ],
)
def test_an_org_admins_erasure_records_the_label_namespaces_of_each_name_it_shows(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    claims: tuple[str, ...],
    lost: Any,
    holds_read: bool,
) -> None:
    """Fails when the stored answer of an org admin's erasure of a namespace whose default
    label names `label`, which carries no label of its own, records another check than
    viewer on `label`, is not served to a repeat while the org admin reads `label`, or is
    served after it stopped: the repeat runs and the handler refuses the name as unknown,
    as the same call with no key, before any saga. The restricted `n` is read through the
    token's claim, which the hold read records too, so the label step's own check is the
    one that records it only where the hold store cannot be read; `team` is read through
    the org admin's own reach, which the label step alone records. An erasure's answer
    counts the rows it erased there."""
    _labelled(monkeypatch, {"lobby": [label]})
    started = _sagas_start(served, monkeypatch)
    if not holds_read:
        _holds_unread(monkeypatch)
    body = _an_org_admin_erases(served, monkeypatch, ["lobby"], claims)
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("completed", False)
    assert list(served.env.wired.checks.values()) == [{label: "VIEWER"}]
    assert _erased(served, body, "key") == (first, True)
    lost(served, monkeypatch, label)
    assert _erased(served, body, "key") == _UNKNOWN
    assert _erased(served, body, "") == _UNKNOWN
    assert started == [body["scope_value"]]


def _an_org_admin_reads(
    served: _Served, monkeypatch: pytest.MonkeyPatch, name: str, *, signed_in: bool
) -> None:
    """Signs in an org admin of `o` that holds a direct viewer grant on `name`: its own
    sign-in, which names no namespace and reaches `name` through the grant
    (`authz._sign_in_grant`), or a token that names `name`."""
    if signed_in:
        # a sign-in session of Loom's own (`loom login`, the dashboard)
        token = dataclasses.replace(
            _token(person=True, role=Role.ORG_ADMIN),
            namespaces=(),
            session_id="sid-1",
            first_party=True,
        )
        assert token.own_sign_in and authz.org_reach(token, "o")
        _sign_in(served.env, monkeypatch, token)
    else:
        _an_org_admin(served, monkeypatch, (name,))
    served.grants[name] = Role.VIEWER


def _a_shared_collection(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The org's collection tree holds `name`, a root, and no principal is in a group: a
    collection's own check (`sharing.check`) counts the grant maps, which the stand-in
    gives every subject alike, so they are granted and revoked together."""

    async def _tree(_org: str) -> sharing.Tree:
        return sharing.Tree(parent={name: ""})

    async def _no_groups(*_a: Any) -> list[str]:
        return []

    monkeypatch.setattr(sharing, "tree", _tree)
    monkeypatch.setattr(sharing, "groups_of", _no_groups)


@pytest.mark.parametrize(
    ("labels", "holds_read", "signed_in", "kind", "scope"),
    [
        ({"sealed": ["home"]}, True, False, "namespace", "namespace"),
        ({"sealed": ["home"]}, False, False, "namespace", "namespace"),
        ({"sealed": ["home"]}, True, True, "namespace", "namespace"),
        ({}, True, False, "namespace", "namespace"),
        ({}, False, False, "namespace", "namespace"),
        ({}, True, True, "namespace", "namespace"),
        ({}, False, False, "namespace", "session"),
        ({}, False, False, "namespace", "namespace_list"),
        ({}, False, False, "repository", "namespace"),
        ({}, True, True, "repository", "namespace"),
        ({}, False, False, "collection", "namespace"),
        ({}, True, True, "collection", "namespace"),
    ],
)
def test_an_org_admins_erasure_of_a_restricted_name_it_reads_asks_its_grant_at_a_repeat(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    labels: Any,
    holds_read: bool,
    signed_in: bool,
    kind: str,
    scope: str,
) -> None:
    """Fails when the stored answer of an org admin's erasure of a restricted name, where
    its direct grant is viewer, so its admin check refuses and the org-wide view shows the
    name, records another check than viewer on that name, is not served while that grant
    stands, or is served once it is gone: the gate's check of the name at the repeat
    refuses as the view does, for a collection through its grants (`sharing.check`), which
    here hold the same grant for every subject, granted and revoked with the direct one. The
    name is `sealed`, labelled `home` or with no label, a repository or not, or the
    collection `col-sealed`. The org admin's token names it, or is its own sign-in, which
    names no namespace and reaches it through the grant
    (`authz._sign_in_grant`). The hold read records the names the token names; the view's
    own record of the restricted name is the one where the token does not name it, or
    where the hold store cannot be read. Where `sealed` is a repository, the view's check
    of the token without its own reach (`CachedGate.verdict_without_reach`) records
    nothing, and the view's own record of the restricted name is the one that does. A
    collection's label step keeps only the namespaces its label names, and the view's own
    record is the one that keeps the collection. The erasure's scope is the namespace,
    a session in it or a list of it alone, each decided by the view's check of the name
    (`_refuse_hidden_namespace`)."""
    name = "col-sealed" if kind == "collection" else "sealed"
    _labelled(monkeypatch, labels)
    started = _sagas_start(served, monkeypatch)
    if not holds_read:
        _holds_unread(monkeypatch)
    asked: list[str] = []
    if kind == "repository":

        async def _is_repository(_org: str, namespace: str, **_: bool) -> bool:
            asked.append(namespace)
            return namespace == "sealed"

        monkeypatch.setattr(directory(), "is_repository", _is_repository)
    if kind == "collection":
        monkeypatch.setattr(by_id_cases, "_RESTRICTED", (*_RESTRICTED, name))
        _a_shared_collection(monkeypatch, name)
    _an_org_admin_reads(served, monkeypatch, name, signed_in=signed_in)
    value = {
        "namespace": name,
        "session": json.dumps({"namespace": name, "session_id": "s-1"}),
        "namespace_list": json.dumps([name]),
    }[scope]
    body = {"org": "o", "scope_type": scope, "scope_value": value, "requester": "a"}
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("completed", False)
    assert list(served.env.wired.checks.values()) == [{name: "VIEWER"}]
    assert asked == (["sealed"] if kind == "repository" else [])
    assert _erased(served, body, "key") == (first, True)
    served.grants[name] = None
    assert _erased(served, body, "key") == _UNKNOWN
    assert _erased(served, body, "") == _UNKNOWN
    assert started == [value]


def _speakers_start(served: _Served, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The steps of a speaker `erasure.request` after its check (`speaker_saga.authorize`),
    as stand-ins: its preview checks pass, its saga registers and runs detached at once,
    and the saga's ledger row is not read back. Grant maps hold `served.grants`
    (`_grant_maps_hold`). The list it answers takes the namespaces of each saga started."""
    started: list[list[str]] = []

    async def _prepared(inp: ErasureRequestInput, **_k: Any) -> ErasureRequestInput:
        return inp

    async def _ready(*_a: Any, **_k: Any) -> None:
        return None

    async def _detached(inp: ErasureRequestInput, **_k: Any) -> str:
        started.append(sorted(parse_speaker_scope(inp.scope_value).namespaces))
        return f"er-{len(started)}"

    async def _no_row(*_a: Any) -> None:
        return None

    monkeypatch.setattr(speaker_saga, "prepare", _prepared)
    monkeypatch.setattr(erasure_handlers, "require_derived_rollout", _ready)
    monkeypatch.setattr(erasure_handlers, "require_per_item_rollout", _ready)
    monkeypatch.setattr(erasure_handlers, "run_erasure_detached", _detached)
    monkeypatch.setattr(erasure_handlers.erasure_ledger, "fetch_request_status", _no_row)
    _grant_maps_hold(served, monkeypatch)
    return started


def _a_speaker_erasure(names: list[str]) -> dict[str, Any]:
    """The body of a speaker erasure in `names` of one person, by email."""
    scope = {"namespaces": names, "identifiers": {"emails": ["ana@acme.com"]}}
    return {
        "org": "o",
        "scope_type": "speaker",
        "scope_value": json.dumps(scope),
        "requester": "a",
        "preview_sha256": "0" * 64,
    }


@pytest.mark.parametrize(
    ("signed_in", "kind"),
    [
        (True, "namespace"),
        (False, "namespace"),
        (True, "collection"),
        (False, "collection"),
        (True, "open_collection"),
    ],
)
def test_an_org_admins_speaker_erasure_of_a_name_its_view_admits_asks_its_grant_at_a_repeat(
    served: _Served, monkeypatch: pytest.MonkeyPatch, signed_in: bool, kind: str
) -> None:
    """Fails when the stored answer of an org admin's speaker erasure in a restricted name
    where its direct grant is viewer, so its admin check refuses and the org-wide view
    (`org_view.org_wide_view`) admits the name through the restricted gate's verdict, and
    a collection through its grants (`sharing.readable`), records another check than
    viewer on that name, is not served while that grant stands, or is served once it is
    gone: the repeat runs, and the view refuses the name, as the same call with no key,
    before any saga starts. The name is `sealed`, the collection `col-sealed`, or the
    collection `col-open`, which is not restricted and which the view admits through its
    grants alone; a collection's grants here hold the same grant for every subject. The
    org admin's token names the name, or is its own sign-in."""
    name = {"namespace": "sealed", "collection": "col-sealed"}.get(kind, "col-open")
    _labelled(monkeypatch, {})
    _a_shared_collection(monkeypatch, name)
    monkeypatch.setattr(by_id_cases, "_RESTRICTED", (*_RESTRICTED, "col-sealed"))
    started = _speakers_start(served, monkeypatch)
    _an_org_admin_reads(served, monkeypatch, name, signed_in=signed_in)
    body = _a_speaker_erasure([name])
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("in_progress", False)
    assert list(served.env.wired.checks.values()) == [{name: "VIEWER"}]
    assert _erased(served, body, "key") == (first, True)
    served.grants[name] = None
    refused = (403, "AUTH_INSUFFICIENT")
    assert _erased(served, body, "key") == refused
    assert _erased(served, body, "") == refused
    assert started == [[name]]


@pytest.mark.parametrize("signed_in", [True, False])
def test_an_org_admins_speaker_erasure_across_names_records_what_its_view_decided_alone(
    served: _Served, monkeypatch: pytest.MonkeyPatch, signed_in: bool
) -> None:
    """Fails when an org admin's speaker erasure across `home`, which is not restricted,
    `code`, a repository, and the restricted `sealed`, where its direct grant is viewer,
    records another check than viewer on `sealed`. The view admits `home` and `code` by
    the org admin's own reach, and keeps every repository for an erasure
    (`erasing=True`): a recorded check of `code` would ask the gate's rule for a
    repository, which the view did not ask and which could refuse a repeat the view
    admits, and a check of either spends the 32-check bound. Fails also when the repeat
    is not served while the grant on `sealed` stands, or is served once it is gone."""
    _labelled(monkeypatch, {})
    _a_shared_collection(monkeypatch, "col-open")
    started = _speakers_start(served, monkeypatch)

    async def _is_repository(_org: str, namespace: str, **_: bool) -> bool:
        return namespace == "code"

    monkeypatch.setattr(directory(), "is_repository", _is_repository)
    _an_org_admin_reads(served, monkeypatch, "sealed", signed_in=signed_in)
    body = _a_speaker_erasure(["home", "code", "sealed"])
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("in_progress", False)
    assert list(served.env.wired.checks.values()) == [{"sealed": "VIEWER"}]
    assert _erased(served, body, "key") == (first, True)
    served.grants["sealed"] = None
    refused = (403, "AUTH_INSUFFICIENT")
    assert _erased(served, body, "key") == refused
    assert _erased(served, body, "") == refused
    assert started == [["code", "home", "sealed"]]


def test_a_speaker_erasure_whose_classification_fails_after_its_view_is_refused(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org admin's speaker erasure of `home`, which is not restricted, and
    the restricted `sealed`, both of which its org-wide view admits, is not refused 403,
    marked the server's, when the classification it reads to tell which names it records
    fails after the view's own read succeeded, as a directory outage can under Postgres:
    answering 500, or recording viewer on a name it could not tell, which would refuse
    every keyed repeat once the directory answers and start another saga. It starts no
    saga and stores no answer."""
    _labelled(monkeypatch, {})
    _a_shared_collection(monkeypatch, "col-open")
    started = _speakers_start(served, monkeypatch)
    _an_org_admin_reads(served, monkeypatch, "sealed", signed_in=True)
    viewed: list[bool] = []
    view_read = speaker_saga.org_wide_view_read

    async def _viewed(*a: Any, **k: Any) -> Any:
        read = await view_read(*a, **k)
        viewed.append(True)
        return read

    is_restricted = directory().is_restricted

    async def _down_once_viewed(org: str, namespace: str) -> bool:
        if viewed:
            raise ClassificationUnavailable("the directory cannot be read")
        return await is_restricted(org, namespace)

    marked: list[bool] = []
    mark = speaker_saga.note_answered_unverified

    def _marked() -> None:
        marked.append(True)
        mark()

    monkeypatch.setattr(speaker_saga, "org_wide_view_read", _viewed)
    monkeypatch.setattr(directory(), "is_restricted", _down_once_viewed)
    monkeypatch.setattr(speaker_saga, "note_answered_unverified", _marked)
    body = _a_speaker_erasure(["home", "sealed"])
    assert _erased(served, body, "key") == (403, "AUTH_INSUFFICIENT")
    assert (marked, started, served.env.wired.stored) == ([True], [], {})


def test_an_org_admins_erasure_of_a_labelled_collection_records_its_labels_namespaces(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the stored answer of an org admin's erasure of a collection labelled
    `team`, which the org admin erases though it does not read it, records the collection,
    whose check at the repeat would refuse and start another saga, instead of viewer on
    `team`; or when the repeat is served after `team` became restricted with no grant."""
    _labelled(monkeypatch, {"col-team": ["team"]})
    started = _sagas_start(served, monkeypatch)
    body = _an_org_admin_erases(served, monkeypatch, ["col-team"])
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("completed", False)
    assert list(served.env.wired.checks.values()) == [{"team": "VIEWER"}]
    assert _erased(served, body, "key") == (first, True)
    _it_is_restricted_since(served, monkeypatch, "team")
    assert _erased(served, body, "key") == _UNKNOWN
    assert started == [body["scope_value"]]


def test_a_label_namespaces_own_label_runs_an_erasure_repeat_of_a_collection_alone(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, with `lobby` and the collection `col-team` labelled `team` and `team`
    labelled `vault`, which the org admin does not read, the label step refuses either (it
    leaves out `team`'s own label); when the repeat of a keyed erasure of `lobby` is not
    served its stored answer, though its recorded check of `lobby` takes the same label
    step; or when that of `col-team` is: its recorded check of `team` takes `team`'s own
    label, which refuses, so the repeat starts another saga."""
    _labelled(monkeypatch, {"lobby": ["team"], "col-team": ["team"], "team": ["vault"]})
    started = _sagas_start(served, monkeypatch)
    lobby = _an_org_admin_erases(served, monkeypatch, ["lobby"])
    first, replayed = _erased(served, lobby, "key-lobby")
    assert (first["status"], replayed) == ("completed", False)
    assert _erased(served, lobby, "key-lobby") == (first, True)
    team = _an_org_admin_erases(served, monkeypatch, ["col-team"])
    first, replayed = _erased(served, team, "key-team")
    assert (first["status"], replayed) == ("completed", False)
    assert list(served.env.wired.checks.values()) == [{"lobby": "VIEWER"}, {"team": "VIEWER"}]
    again, replayed = _erased(served, team, "key-team")
    assert (again["erasure_id"], replayed) == ("er-3", False)
    assert started == [lobby["scope_value"], team["scope_value"], team["scope_value"]]


@_TRANSPORTS
def test_a_label_namespaces_own_label_is_asked_at_a_join_repeat(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when, with `lobby` labelled `n` and `n` labelled `vault`, which the caller
    does not read, the join's label step refuses `lobby`, or when the repeat of a keyed
    join is served or refused: its recorded check of `n` takes `n`'s own label, which
    refuses, so the join runs and answers as the first call did."""
    _labelled(monkeypatch, {"lobby": ["n"], "n": ["vault"]})
    joined = _a_join_files_a_request(monkeypatch)
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "lobby"}
    first, replayed = _status(served, _JOIN, body, transport, key)
    assert (first["status"], replayed) == ("pending", False)
    assert list(served.env.wired.checks.values()) == [{"n": "VIEWER"}]
    assert _status(served, _JOIN, body, transport, key) == (first, False)
    assert joined == ["lobby", "lobby"]


_BOUND = post_rows.MAX_HANDLER_CHECKS


@pytest.mark.parametrize(
    ("claims", "count"),
    [
        ((), _BOUND),
        ((), _BOUND + 1),
        (("n", "sealed", "home"), _BOUND - 3),
        (("n", "sealed", "home"), _BOUND - 2),
    ],
)
def test_an_erasure_that_records_more_checks_than_the_bound_keeps_no_answer(
    served: _Served, monkeypatch: pytest.MonkeyPatch, claims: tuple[str, ...], count: int
) -> None:
    """Fails when a keyed erasure by an org admin whose token names `claims` of `count`
    namespaces, each labelled `lobby`, which is labelled `home`, so that each records its
    own name, does not also record viewer on each claim the gate admits, keeps no answer
    at the bound of recorded checks, or keeps one past it, where its repeat starts another
    saga."""
    names = [f"ns-{i:02d}" for i in range(count)]
    _labelled(monkeypatch, {"lobby": ["home"], **dict.fromkeys(names, ["lobby"])})
    started = _sagas_start(served, monkeypatch)
    body = _an_org_admin_erases(served, monkeypatch, names, claims)
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("completed", False)
    kept = list(served.env.wired.checks.values())
    if count + len(claims) == _BOUND:
        assert kept == [dict.fromkeys([*names, *claims], "VIEWER")]
        assert _erased(served, body, "key") == (first, True)
        assert started == [body["scope_value"]]
    else:
        assert (kept, served.env.wired.stored) == ([], {})
        again, replayed = _erased(served, body, "key")
        assert (again["erasure_id"], replayed) == ("er-2", False)
        assert started == [body["scope_value"], body["scope_value"]]


def test_names_that_share_a_label_record_its_namespace_once(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a keyed erasure by an org admin of more namespaces than the bound of
    recorded checks, each labelled `home`, which carries no label of its own, records
    another check than viewer on `home` alone, or keeps no answer to serve its repeat."""
    names = [f"ns-{i:02d}" for i in range(_BOUND + 8)]
    _labelled(monkeypatch, dict.fromkeys(names, ["home"]))
    started = _sagas_start(served, monkeypatch)
    body = _an_org_admin_erases(served, monkeypatch, names)
    first, replayed = _erased(served, body, "key")
    assert (first["status"], replayed) == ("completed", False)
    assert list(served.env.wired.checks.values()) == [{"home": "VIEWER"}]
    assert _erased(served, body, "key") == (first, True)
    assert started == [body["scope_value"]]


def _caller() -> AuthInfo:
    return AuthInfo(
        subject="alice", org="o", namespaces=("*",), roles=(Role.ADMIN,), is_service_account=False
    )


def test_a_refused_check_another_principals_check_and_a_check_outside_the_handler_record_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check is kept that refused, that judged another principal than the
    request's, that named no namespace, or that ran before or after the handler; when a
    lower role replaces a higher one kept for the same namespace, or a higher one does
    not replace a lower one; or when a check made while diagnostics are hidden is lost."""

    async def _claims(_auth: Any, _role: Role, _org: Any = None, namespace: Any = None, **_: Any):
        if namespace == "refused":
            raise PermissionError("refused")

    async def _checks() -> dict[tuple[str, str], tuple[str, int]]:
        caller, another = _caller(), dataclasses.replace(_caller(), subject="bob")
        request_work.begin()
        auth_context.current_auth_var.set(caller)
        await authz.check_authorized(caller, Role.VIEWER, "o", "before")
        with request_work.handler_checks_noted():
            await authz.check_authorized(caller, Role.WRITER, "o", "held")
            await authz.check_authorized(caller, Role.VIEWER, "o", "held")
            await authz.check_authorized(caller, Role.VIEWER, "o", "raised")
            await authz.check_authorized(caller, Role.ADMIN, "o", "raised")
            await authz.check_authorized(dataclasses.replace(caller), Role.VIEWER, "o", "equal")
            await authz.check_authorized(another, Role.ADMIN, "o", "anothers")
            await authz.check_authorized(caller, Role.ADMIN, "o", None)
            with pytest.raises(PermissionError):
                await authz.check_authorized(caller, Role.VIEWER, "o", "refused")
            with private_work():
                await authz.check_authorized(caller, Role.ADMIN, "o", "hidden")
        await authz.check_authorized(caller, Role.ADMIN, "o", "after")
        return request_work.handler_checks()

    monkeypatch.setattr(authz, "_check_authorized_claims", _claims)
    assert asyncio.run(_checks()) == {
        ("o", "held"): ("WRITER", int(Role.WRITER)),
        ("o", "raised"): ("ADMIN", int(Role.ADMIN)),
        ("o", "equal"): ("VIEWER", int(Role.VIEWER)),
        ("o", "hidden"): ("ADMIN", int(Role.ADMIN)),
    }
    assert request_work.handler_checks() == {}  # outside a request


def test_the_tracker_source_handlers_keep_their_verdict_on_a_restricted_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `sources._admits`, which decides a restricted namespace of a tracker
    source by its own rule and not by the gate, keeps no check for the caller it admits
    there, or another one than admin: the stored answer of `tracker.source.remove` or
    `tracker.source.set_mapping` would record nothing of that verdict. Fails also when it
    keeps a check for a caller whose grant there is below admin, whom it refuses."""
    grant = [Role.ADMIN]

    async def _restricted(_org: str, _namespace: str) -> bool:
        return True

    async def _grant(_org: str, _namespace: str, _subject: str) -> Role | None:
        return grant[0]

    async def _verdict() -> tuple[bool, dict[tuple[str, str], tuple[str, int]]]:
        caller = _caller()
        request_work.begin()
        auth_context.current_auth_var.set(caller)
        with request_work.handler_checks_noted():
            admitted = await tracker_sources._admits(caller, "o", "vault", flagged=False)
        return admitted, request_work.handler_checks()

    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(
        "server.auth.directory.directory", lambda: SimpleNamespace(is_restricted=_restricted)
    )
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    assert asyncio.run(_verdict()) == (True, {("o", "vault"): ("ADMIN", int(Role.ADMIN))})
    grant[0] = Role.WRITER
    assert asyncio.run(_verdict()) == (False, {})


def _stored_with(
    monkeypatch: pytest.MonkeyPatch, noted: list[tuple[str, str, Role]], **flags: Any
) -> list[dict[str, str]]:
    """The checks each stored answer of one served keyed call records, for a writer op
    the gate admitted on `o`/`gated`, whose handler was admitted on each of `noted`."""
    recorded: list[dict[str, str]] = []
    op = SimpleNamespace(
        name="memory.set",
        budget_p99_ms=10,
        audit=False,
        idempotent=True,
        required_role=Role.WRITER,
        **{"row_scoped": False, **flags},
    )

    async def _store(**kw: Any) -> None:
        recorded.append(kw["handler_checks"])

    async def _call() -> None:
        bag = request_work.begin()
        bag.admitted = ("o", "gated")
        with request_work.handler_checks_noted():
            for org, namespace, role in noted:
                request_work.note_handler_check(org, namespace, role.name, int(role))
        await post_rows.post_handler_rows(
            op,  # type: ignore[arg-type]
            transport="http",
            request_id="r",
            org="o",
            namespace="gated",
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


def test_more_pairs_than_the_bound_and_a_pair_of_another_org_store_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a served keyed call stores an answer though its handler was admitted on
    more namespaces than `MAX_HANDLER_CHECKS` beside the one the role gate checked, or on
    a namespace of another org than the one the call is admitted in; when a call at the
    bound stores none; or when the pair the role gate asks again counts toward the bound
    or is recorded at the op's role or a lower one, or is left out at a higher one."""
    bound = post_rows.MAX_HANDLER_CHECKS
    assert bound == 32
    gated = [("o", "gated", Role.WRITER), ("o", "gated", Role.VIEWER)]
    at_bound = [("o", f"ns-{i}", Role.VIEWER) for i in range(bound)]
    assert _stored_with(monkeypatch, [*gated, *at_bound]) == [
        {f"ns-{i}": "VIEWER" for i in range(bound)}
    ]
    assert _stored_with(monkeypatch, [*at_bound, ("o", "one-more", Role.VIEWER)]) == []
    assert _stored_with(monkeypatch, [("another", "n", Role.VIEWER)]) == []
    assert _stored_with(monkeypatch, [("another", "gated", Role.VIEWER)]) == []
    assert _stored_with(monkeypatch, gated) == [{}]
    assert _stored_with(monkeypatch, [("o", "gated", Role.ADMIN)]) == [{"gated": "ADMIN"}]
    assert _stored_with(monkeypatch, []) == [{}]


def test_the_rows_namespace_is_recorded_only_above_the_ops_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stored answer of an op addressed by a row's id records, as a check,
    the namespace it records as holding the row at the op's role or a lower one, which
    the repeat asks anyway, or leaves out a higher role its handler asked there."""
    held = ("o", "held")

    def _noting_the_row(role: Role) -> list[dict[str, str]]:
        note = request_work.note_handler_check

        def _note(org: str, namespace: str, name: str, rank: int) -> None:
            request_work.note_row_namespace(*held)
            note(org, namespace, name, rank)

        monkeypatch.setattr(request_work, "note_handler_check", _note)
        try:
            return _stored_with(monkeypatch, [(*held, role)], row_scoped=True)
        finally:
            monkeypatch.setattr(request_work, "note_handler_check", note)

    assert _noting_the_row(Role.WRITER) == [{}]
    assert _noting_the_row(Role.ADMIN) == [{"held": "ADMIN"}]


@_TRANSPORTS
def test_an_answer_that_records_no_check_is_served_and_an_unknown_role_is_not(
    served: _Served, transport: str
) -> None:
    """Fails when a stored answer that records no check is not served as the role gate
    admits the call, with no check asked; when one that records a role name this build
    does not know is served, or asked as any role: its repeat runs; or when one that
    records a check is held by a call admitted in no org, or a check is asked for it."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    (row_key,) = served.env.wired.checks
    served.env.wired.checks[row_key] = {}
    served.grants["n"] = None
    runs, reach = len(served.handled), len(served.reach)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, True)
    assert (served.handled[runs:], served.reach[reach:]) == ([], [])
    served.grants.clear()
    served.env.wired.checks[row_key] = {"n": "OWNER"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert served.handled[runs:] == ["n"]
    assert served.reach[reach:] == [("n", "VIEWER")]  # the handler's own check
    in_no_org = gates.Target(None, None, None, None)
    recorded = idempotency.CacheHit(200, _FOUND, {}, handler_checks={"n": "VIEWER"})
    assert asyncio.run(gates._handler_checks_held(in_no_org, recorded)) is False
    assert served.reach[reach:] == [("n", "VIEWER")]


@_TRANSPORTS
def test_a_repeat_whose_check_cannot_be_verified_is_not_served_and_is_the_servers(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a stored answer is served although a recorded check could not be
    verified (a read it needs failed), or when that call, which runs as one sent with no
    key, is not filed as the server's."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    row_reach, asked = authz.row_reach, []

    async def _unreadable_at_first(org: str, namespace: str, *args: Any) -> bool | None:
        asked.append(namespace)
        return None if len(asked) == 1 else await row_reach(org, namespace, *args)

    monkeypatch.setattr(authz, "row_reach", _unreadable_at_first)
    runs, rows = len(served.handled), len(served.rows)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert (asked, served.handled[runs:]) == (["n", "n"], ["n"])
    (row,) = served.rows[rows:]
    assert (row.success, row.status_class, row.namespace) == (True, "server", "home")


@_TRANSPORTS
def test_a_key_in_use_is_answered_before_the_recorded_checks(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a caller who no longer holds what the stored answer of its key records
    is not answered 409 IDEMPOTENT_CONFLICT for another body under the key, or 503
    IDEMPOTENT_IN_PROGRESS while a request with the key still runs: when either call
    asks a recorded check, runs a handler or changes the stored answer."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    served.grants["n"] = None
    stored = dict(served.env.wired.stored)
    runs, reach = len(served.handled), len(served.reach)
    status = {"http": (409, 503), "mcp": (None, None)}[transport]
    another = {**body, "other": "sealed"}
    assert _key_refusal(served, served.asks, another, transport, key) == (  # type: ignore[arg-type]
        status[0],
        "IDEMPOTENT_CONFLICT",
    )

    async def _still_running(_key: str, _body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=None, conflict=True, in_progress=True)

    monkeypatch.setattr(idempotency, "check", _still_running)
    assert _key_refusal(served, served.asks, body, transport, key) == (  # type: ignore[arg-type]
        status[1],
        "IDEMPOTENT_IN_PROGRESS",
    )
    assert (served.handled[runs:], served.reach[reach:]) == ([], [])
    assert served.env.wired.stored == stored


@_TRANSPORTS
@pytest.mark.parametrize(
    ("token_org", "role"),
    [("o", Role.VIEWER), ("*", Role.PLATFORM_ADMIN), ("another", Role.PLATFORM_ADMIN)],
)
def test_a_stored_answer_is_filed_under_the_org_the_call_acted_in(
    served: _Served, monkeypatch: pytest.MonkeyPatch, token_org: str, role: Role, transport: str
) -> None:
    """Fails when the stored answer of a call made in org `o` by a token of `o`, or by a
    platform admin's token of every org or of another org through its platform grant on the
    namespace, is filed under another org than `o`, when its key is hashed over another org
    than the token's, or when the repeat, whose key is hashed the same way, is not served
    it."""
    filed: list[str] = []
    hashed: list[str] = []
    store, scoped_key = idempotency.store, idempotency.scoped_key

    async def _platform_grant(org: str, subject: str) -> Any:
        assert (org, subject) == ("o", "platform:alice")
        return SimpleNamespace(rank=lambda ns: grant_rank("viewer") if ns == "home" else 0)

    if token_org != "o":
        monkeypatch.setattr("server.core.grant_cache.grant_map", _platform_grant)

    async def _store(*args: Any, **kw: Any) -> None:
        filed.append(kw["org"])
        await store(*args, **kw)

    def _scoped_key(client_key: str, **kw: Any) -> str:
        hashed.append(kw["org"])
        return scoped_key(client_key, **kw)

    monkeypatch.setattr(idempotency, "store", _store)
    monkeypatch.setattr(idempotency, "scoped_key", _scoped_key)
    _sign_in(served.env, monkeypatch, dataclasses.replace(_token(), org=token_org, roles=(role,)))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home"}
    assert _answer(served, served.env.by_key, body, transport, key) == (_FOUND, False)
    assert (filed, hashed) == (["o"], [token_org])
    assert _answer(served, served.env.by_key, body, transport, key) == (_FOUND, True)
    assert (filed, hashed) == (["o"], [token_org, token_org])


# The names of `authz.__all__` that answer for a principal and keep no check, with why.
_NOTES_NOTHING = {
    "restricted_allows": "the listing filter built on it would keep every restricted name",
    "restricted_refusal": (
        "a handler that decides with it asks `row_in_scope` at admin next or notes its verdict"
    ),
    "restricted_verdict": "the listing filter built on it would keep every restricted name",
    "claims_reach": (
        "notes no admission itself: its callers note theirs (the label step inside "
        "`check_authorized`, `_gate_reads`, and `admits`, which notes the namespace it admits "
        "or each namespace of its label), judge a copy rule owner's kept claims, or admit "
        "nobody by themselves (`hidden_names` hides names, `holds` counts whom a label change "
        "cuts off)"
    ),
    "audience_withholds": "judges the request's narrowed audience, not the caller",
    "audience_cuts": (
        "judges the request's narrowed audience and the bot's working namespaces, not the "
        "caller's role"
    ),
    "org_reach": "reads the token's own flat role, which a stored answer does not record",
    "org_admin_of": "reads the token's own flat role, which a stored answer does not record",
    "names_namespace": "reads the token's claim alone and admits nobody",
    "check_preamble": "refuses and admits nobody; `check_authorized` runs it and notes the verdict",
    "unwielded_note": "words a refusal",
    "holds_unwielded": "words a refusal",
    "claim_cap": "a grant reader",
    "live_claims": "a grant reader",
    "creator_grant": "a grant reader for a delegated token's creator",
    "lists_as_flat_admin": "filters read-only listings for the caller and any creator",
    "grant_role_for": "a grant reader",
    "read_grant_role": "a grant reader",
    "may_be_restricted": "reads the classification",
    "grant_rank": "maps a role name",
    "grant_role": "maps a role name",
    "gate_flags": "reads an op's flags",
    "note_admitted": "the note itself",
    "GRANT_ROLES": "a constant",
    "Role": "the role type",
}
# The private functions of `authz` that decide nothing a stored answer could record, with
# why. Every other private function of `authz` is a step of the gate, a grant read or the
# token whose check keeps nothing (`_without_reach`), and is scanned (`_DECIDES_UNNOTED`):
# a new one is, unless it is listed here.
_DECIDES_NOTHING = {
    **dict.fromkeys(
        [
            "_missing_words",
            "_denied_message",
            "_creator_named",
            "_uncovered_message",
            "_unnamed_message",
            "_claims_refusal",
            "_for_wording",
            "_scoped_refusal",
            "_scoped_words",
            "_write_claim_refusal",
            "_capped_message",
            "_access_hint",
            "_refused",
            "_not_org_admin_of",
            "_org_admin_way_in",
        ],
        "words a refusal",
    ),
    **dict.fromkeys(
        ["_person_decision", "_forgets_of", "_forget_orgs", "_read_and_keep"],
        "keeps or drops the memo of a person's decisions",
    ),
    **dict.fromkeys(
        ["_is_code_namespace", "_closed_repository", "_may_be_deleted"],
        "classifies a namespace and judges no caller",
    ),
    "_spans_orgs": "reads the token's own org claim and flat role",
}


def _top_level_names(module: Path) -> set[str]:
    """Each function a module defines at its top level, and each name an assignment there
    binds (`_check_claims = marks_unverified(_check_caller)`)."""
    names: set[str] = set()
    for node in ast.parse(module.read_text()).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


# Every private function of `authz`, one an assignment binds included.
_AUTHZ_PRIVATE = {
    name
    for name in _top_level_names(_AUTHZ)
    if name.startswith("_") and inspect.isroutine(getattr(authz, name, None))
}
# The functions above that judge a principal on a namespace or in an org, or read its
# grant there, the three others of `authz` that `__all__` does not name and that read a
# grant (`subject_grant_role`, `account_grant_role`, `delegated_role`), and its private
# functions but those of `_DECIDES_NOTHING`, the caller's own check (`_check_caller`) among
# them. A function that decides with one, reads a grant map itself (`_GRANT_READ`), or asks
# a check inside a block that keeps none (`_UNKEPT`) notes its check
# (`authz.note_admitted`), serves only ops that set `replays=False`, or is listed in
# `_UNNOTED_CALLERS`, by file and function, with why its stored answer records no check of
# it, or which function notes its verdict.
_GRANT_READ = "grant_map"
_UNKEPT = "handler_checks_unnoted"
_DECIDES_UNNOTED = (_AUTHZ_PRIVATE - set(_DECIDES_NOTHING)) | {
    "restricted_allows",
    "restricted_refusal",
    "restricted_verdict",
    "claims_reach",
    "org_reach",
    "org_admin_of",
    "creator_grant",
    "lists_as_flat_admin",
    "grant_role_for",
    "read_grant_role",
    "subject_grant_role",
    "account_grant_role",
    "delegated_role",
    "claim_cap",
    "live_claims",
    "names_namespace",
    "check_preamble",
}
# Each name `_unnoted_callers` looks for, with the module that defines it.
_SCANNED = {
    **dict.fromkeys(_DECIDES_UNNOTED, _AUTHZ),
    _GRANT_READ: _SERVER / "core" / "grant_cache.py",
    _UNKEPT: _SERVER / "core" / "request_work.py",
}


def _held(monkeypatch: pytest.MonkeyPatch, check: Any) -> dict[tuple[str, str], tuple[str, int]]:
    """What a true verdict of `check`, asked inside a handler, keeps."""

    async def _admits(*_a: Any, **_k: Any) -> None:
        return None

    async def _run() -> dict[tuple[str, str], tuple[str, int]]:
        request_work.begin()
        auth_context.current_auth_var.set(_caller())
        with request_work.handler_checks_noted():
            assert await check() is not False
        return request_work.handler_checks()

    monkeypatch.setattr(authz, "_check_authorized_claims", _admits)
    return asyncio.run(_run())


def test_every_function_that_decides_the_callers_role_on_a_namespace_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a name of `authz.__all__` that answers whether the calling principal
    holds a role on a namespace keeps no check for a true verdict and is not listed with
    its reason: a stored answer its verdict decided would be served with no check. Fails
    also when `CachedGate.admits_without_reach` keeps no check for a platform admin, who
    reaches past no claim: its answer is the gate's own, as for any token without an org
    admin's reach."""

    async def _no_grants(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(rank=lambda _namespace: 0)

    async def _nobody(*_a: Any, **_k: Any) -> None:
        return None

    async def _reads_n() -> bool:
        return await authz.readable_among("o", ["n"], unverified="test") == ["n"]

    monkeypatch.setattr("server.core.grant_cache.grant_map", _no_grants)
    monkeypatch.setattr("server.auth.service_accounts.inheriting_creator", _nobody)
    monkeypatch.setattr("server.auth.tenancy.acted_for_and_held", _nobody)
    # each check, with the role its true verdict on `n` keeps
    notes = {
        "check_authorized": (
            lambda: authz.check_authorized(_caller(), Role.WRITER, "o", "n"),
            Role.WRITER,
        ),
        "row_in_scope": (lambda: authz.row_in_scope("o", "n", Role.WRITER), Role.WRITER),
        "row_reach": (lambda: authz.row_reach("o", "n", Role.WRITER), Role.WRITER),
        "CachedGate": (
            lambda: authz.CachedGate(_caller(), "o").admits("n", Role.WRITER),
            Role.WRITER,
        ),
        # asks `row_reach` at viewer for each namespace it is given
        "readable_among": (_reads_n, Role.VIEWER),
    }
    assert set(notes) | set(_NOTES_NOTHING) == set(authz.__all__)
    for name, (check, role) in notes.items():
        assert _held(monkeypatch, check) == {("o", "n"): (role.name, int(role))}, name
    lowered = authz.CachedGate(_caller(), "o").admits_without_reach
    kept = {("o", "n"): (Role.WRITER.name, int(Role.WRITER))}
    assert _held(monkeypatch, lambda: lowered("n", Role.WRITER)) == kept
    platform = dataclasses.replace(_caller(), roles=(Role.PLATFORM_ADMIN,))
    monkeypatch.setattr(auth_context, "current_auth", lambda: platform)
    unlowered = authz.CachedGate(platform, "o").admits_without_reach
    assert _held(monkeypatch, lambda: unlowered("n", Role.WRITER)) == kept


_OWN_ROLE = "admits by the token's own flat role, which a stored answer does not record"
# Each function `_unnoted_callers` finds, with why a stored answer records no check of
# it, or which function notes its verdict.
_UNNOTED_CALLERS = {
    ("server/code/app/member_writes.py", "is_member"): (
        "asked by the role gate (`authorize_op`), which runs before a stored answer is read"
    ),
    ("server/code/app/repos.py", "_listing_gate"): (
        "filters closed namespaces in a read-only listing, which stores no answer"
    ),
    ("server/code/app/repos.py", "_my_role"): (
        "words `my_role` of a read-only listing, which stores no answer"
    ),
    ("server/identity/app/caller_home.py", "first_home"): (
        "picks the namespace of an unaddressed search, a read-only op, which stores no answer"
    ),
    ("server/identity/app/caller_home.py", "search_home"): (
        "picks the namespace of an unaddressed search, a read-only op, which stores no answer"
    ),
    ("server/identity/app/invites.py", "_maker_admin"): (
        "judges the maker of an invitation link, not the caller's role: `grants.invite`, "
        "where the maker is the caller, and `grants.accept_invite`, which the maker's "
        "standing admits, keep no answer (`replays=False`); in `grants.list_invites` it "
        "words `stopped` of a listed link and admits nobody"
    ),
    ("server/identity/app/namespace.py", "_delegated_role"): (
        "words `my_role` of a read-only listing, which stores no answer"
    ),
    ("server/identity/app/namespace.py", "_is_admin"): (
        "reads the grant only with auth off; with auth on it asks `row_in_scope` at admin"
    ),
    ("server/identity/app/namespace.py", "admit_restrict"): "notes its verdict itself",
    ("server/identity/app/namespace.py", "handle_namespace_browse"): (
        "filters closed namespaces in a read-only listing, which stores no answer"
    ),
    ("server/identity/app/namespace.py", "require_admin_of_existing"): (
        "asks `row_in_scope` at admin after the restricted gate; the owner a first write "
        "named, whom `owner_completes` admits by the row and the grants of others, records "
        "nothing, so a retry of their completion is served the answer of the call that landed"
    ),
    ("server/identity/app/embedding_endpoint.py", "_require_reach"): _OWN_ROLE,
    ("server/identity/app/org_admin.py", "own_authority"): _OWN_ROLE,
    ("server/memory/app/blacklist.py", "_require_scope_authority"): _OWN_ROLE,
    ("server/identity/app/scim_groups.py", "_caller"): (
        "authenticates the group routes, which are no op and store no answer"
    ),
    ("server/tracker/app/sources.py", "_held"): (
        "words `held_role` of a read-only listing, which stores no answer"
    ),
    ("server/identity/app/namespace_classification.py", "may_administer"): (
        "decides the claim release and adoption routes, which are no op and store no answer"
    ),
    ("server/identity/app/admin_account_routes.py", "revoke_subject"): (
        "takes the org admin path of `/v1/admin/revoke_subject`, a route that is no op and "
        "stores no answer"
    ),
    ("server/insights/app/admin_routes.py", "hidden_namespaces"): (
        "filters the listings of admin routes, which store no answer"
    ),
    ("server/insights/app/admin_routes.py", "hidden_in"): (
        "filters the listings of admin routes, which store no answer"
    ),
    ("server/insights/app/admin_routes.py", "admin_request_alerts"): (
        "decides the request alerts route, which is no op and stores no answer"
    ),
    ("server/insights/app/reads.py", "_kept_unadministered"): (
        "scopes the receipts of `audit.reads`, a read-only op, which stores no answer, and of "
        "an evidence pack, whose op (`compliance.export`) keeps no answer (`replays=False`) and "
        "whose route is no op"
    ),
    ("server/memory/app/copy_rule_standing.py", "_decided"): (
        "judges the kept claims of a rule's owner, not the caller"
    ),
    ("server/identity/app/grants.py", "_check_platform"): (
        "its verdict is noted (`authz.note_admitted` at org_admin)"
    ),
    ("server/identity/app/grants.py", "_claim_names"): (
        "scopes a listing's statement by the token's own claim"
    ),
    ("server/identity/app/platform_grants.py", "handle_org_platform_grants"): (
        "an org-wide listing: its stored answer goes back only to the subject of the org it "
        "was read for, past the org_admin role gate"
    ),
    ("server/tracker/app/sources.py", "_holds_admin"): "its verdict is noted by `_admits`",
    ("server/tracker/app/sources.py", "_administers_restricted"): (
        "its verdict is noted by `_admits`"
    ),
    ("server/identity/app/registration.py", "namespace_claimable"): (
        "reads the grant only with auth off; with auth on it asks `row_reach` at admin"
    ),
    ("server/knowledge/app/connected_accounts.py", "owner_writes"): (
        "judges a source's owner; where that is the caller, `row_in_scope` is asked at writer first"
    ),
    ("server/knowledge/app/connected_accounts.py", "team_owner_standing"): (
        "judges a source's owner, not the caller"
    ),
    ("server/knowledge/app/access_explain.py", "_granted"): (
        "judges the person an explanation names, not the caller; `knowledge.access.explain` "
        "keeps no answer (`replays=False`)"
    ),
    ("server/identity/app/namespace_membership.py", "_inherited_role"): (
        "reads the role a join would replace, which an inheriting account holds through "
        "its creator; the answer is the caller's own standing"
    ),
    ("server/identity/app/namespace_membership.py", "handle_namespace_list_mine"): (
        "lists the namespaces the token names, for a read-only op, which stores no answer"
    ),
    ("server/identity/app/namespace_membership.py", "taken_up"): (
        "narrows a list its callers' own gates decide to what the token names"
    ),
    ("server/identity/app/namespace_membership.py", "kept_from"): (
        "decides whether a namespace the gate refused is answered as a name that does not "
        "exist, and whether a call that names none is told of a repository; it admits "
        "nobody: the role gate (`authorize_op`) authorizes the namespace a call ends with"
    ),
    ("server/code/app/repos.py", "_unreadable_reason"): (
        "words why a row of a read-only listing is not readable, which stores no answer"
    ),
    ("server/knowledge/app/originals.py", "deletes_namespace"): (
        "calls `scopes.names_namespace` of the erasure domain, which shares only its name "
        "with `authz.names_namespace` and judges no caller"
    ),
    ("server/knowledge/app/item_links_read.py", "_unnoted"): (
        "resolves the finding records and decisions at the ends of the rows a links read "
        "holds, before the owner check drops some of them, and keeps none of its checks "
        "(`handler_checks_unnoted`), so none depends on a row the reader may not read; "
        "each namespace one resolves in is one of the links read's scope, whose plan and "
        "label scope noted their checks; it admits nobody"
    ),
    ("server/code/app/repo_admin.py", "_inheritance_widening_refusal"): (
        "asks the restricted gate at admin on the op's own namespace, which the role gate "
        "(`authorize_op`) asked and noted before a stored answer is read; the org admin it "
        "also needs is the token's own flat role, which a stored answer does not record"
    ),
    ("server/code/app/repo_admin.py", "handle_code_repo_remove"): (
        "calls `scopes.names_namespace` of the erasure domain, which shares only its name "
        "with `authz.names_namespace` and judges no caller"
    ),
    ("server/auth/source_registration.py", "_validate"): (
        "its verdict on a presenter's own claims is noted by `AdminPermit.validate`, and the "
        "org admin it also needs is the token's own flat role, which a stored answer does not "
        "record; a kept approval's claims judge its registrant, not the caller"
    ),
    ("server/auth/source_registration.py", "current_permit"): (
        "admits by the token's own flat role (`org_admin_of`), which a stored answer does not "
        "record; `AdminPermit.validate` notes the admin check on the source's namespace"
    ),
    ("server/auth/source_registration.py", "capture"): (
        "admits by the token's own flat role (`org_admin_of`), which a stored answer does not "
        "record, after `check_authorized`, which notes the admin check on the source's namespace"
    ),
    ("server/auth/agents.py", "owns"): (
        "asked by the role gate (`member_writes.authorize_op`), which runs before a stored "
        "answer is read"
    ),
    ("server/auth/agents.py", "granted"): (
        "reads an agent's grants for the namespaces a token minted for it names "
        "(`with_grants`, `grants.share_agent`), not the caller's"
    ),
    ("server/auth/working.py", "working_admits"): (
        "the gate's working rule (`authz._check_authorized_claims`), whose verdict "
        "`check_authorized` notes"
    ),
    ("server/auth/ceiling_access.py", "ceiling_access"): (
        "answers `/v1/whoami`, a route that is no op and stores no answer"
    ),
    ("server/auth/ceiling_access.py", "_restricted_admitted"): (
        "answers `/v1/whoami`, a route that is no op and stores no answer"
    ),
    ("server/auth/context.py", "reads_past_claims"): (
        "answers `/v1/whoami`, a route that is no op and stores no answer"
    ),
    ("server/auth/namespace_labels.py", "declassifies"): (
        "answers `/v1/whoami`, a route that is no op and stores no answer"
    ),
    ("server/auth/namespace_labels.py", "reach"): (
        "the reach `declassifies` asks for `/v1/whoami`, a route that is no op and stores no answer"
    ),
    ("server/auth/routes.py", "whoami"): (
        "reports the token's org reach on a route that stores no answer"
    ),
    ("server/auth/sharing.py", "holds_own_grant"): (
        "answers `/v1/whoami`, a route that is no op and stores no answer"
    ),
    ("server/auth/context.py", "_mapped_grants"): (
        "reads the candidates of the caller's namespace list, each kept only where "
        "`CachedGate.admits` admits it, which notes it (`_gate_readable`)"
    ),
    ("server/auth/context.py", "_person_spellings"): (
        "reads the spellings whose grants give the candidates of the caller's namespace list, "
        "each kept only where `CachedGate.admits` admits it, which notes it (`_gate_readable`)"
    ),
    ("server/auth/context.py", "org_wide_read_shows"): (
        "notes a restricted name it shows at viewer, labelled or not, a restricted repository "
        "or collection included (`authz.note_admitted`); a repeat asks the gate's check of the "
        "name, which for a collection is its grants (`sharing.check`), passed by a group's "
        "grant too, not the restricted gate the view asked (the security page names this "
        "gap). The repository step records nothing for a repository that is not "
        "restricted: it reads the token's platform role or `*` claim "
        "(`_reads_repository_unasked`), or asks "
        "`CachedGate.verdict_without_reach`, whose check runs on the token with its own reach "
        "lowered to writer, not the request's own token, so `note_admitted` records nothing "
        "(the security page names this gap too)"
    ),
    ("server/auth/context.py", "_reads_repository_unasked"): (
        "reads the token's platform role and its `*` claim, which a stored answer does not record"
    ),
    ("server/auth/context.py", "reads_every_namespace"): (
        "reads the token's own flat roles and claim, which a stored answer does not record"
    ),
    ("server/auth/context.py", "restricted_hidden"): (
        "lists the restricted names the restricted gate hides from the caller, for the "
        "org-wide view's listings (`restricted_namespaces_hidden_from`), the incident rollups "
        "and `org_view.org_wide_view`; a listing it filters repeats to the same caller what "
        "it was shown. The speaker erasure, which keeps its answer and is "
        "admitted by the view, records a viewer check of each restricted name and collection "
        "the view admitted (`org_view.note_view_admitted`). `knowledge.reports.update` keeps "
        "its answer too, and the view of a speaker saga's scope decides whether it accepts a "
        "`speaker_erasure` resolution (`speaker_authz.saga_view`), recording nothing: the "
        "answer holds the report's id, state and version, nothing the view shows, and a "
        "repeat writes nothing, while recording each restricted name and collection of a "
        "scope, which names up to 500 namespaces, could pass the 32-check bound and keep no "
        "answer, so a keyed retry would write the update again. The other ops the view "
        "admits to act keep no answer (the speaker preview, `erasure.export`, "
        "`delegation.revoke`)"
    ),
    ("server/auth/context.py", "repositories_hidden"): (
        "lists the repositories an org-wide read hides from the caller, for the org-wide "
        "view's listings, the incident rollups and `org_view.org_wide_view` for a read, which "
        "the speaker erasure's own check leaves out (`erasing=True`); a listing it filters "
        "repeats to the same caller what it was shown. Of the ops a read's view admits to "
        "act, `knowledge.reports.update` keeps its answer and records nothing of the view, "
        "as the `restricted_hidden` entry says, and the others keep no answer (the speaker "
        "preview, `erasure.export`, `delegation.revoke`)"
    ),
    ("server/auth/delegation.py", "creator_role"): (
        "reads the grant of a delegated token's creator, which caps the roles a child token is "
        "minted with (`_allowed_roles`) and a search's `top_k`; it admits nobody"
    ),
    ("server/auth/field_access.py", "_party"): (
        "reads another party's grants for the field classes a read shows unmasked; it admits nobody"
    ),
    ("server/auth/field_access.py", "_plain"): (
        "reads a party's grant map for the field classes a read shows unmasked; it admits nobody"
    ),
    ("server/auth/namespace_labels.py", "_caller_reads"): (
        "the caller's own read of a label namespace (`authz.claims_reach`): its callers note "
        "what they admit (`admits`, `_gate_reads`, the label step inside `check_authorized`) or "
        "admit nobody (`hidden_names`, `holds`)"
    ),
    ("server/auth/namespace_labels.py", "_shared_read"): (
        "runs the read of `_caller_reads` in a task of its own"
    ),
    ("server/auth/namespace_labels.py", "_read_primitives"): (
        "reads the grants of everyone and the public principal for a removal rule's facts; it "
        "judges no caller"
    ),
    ("server/auth/namespace_labels.py", "_gate_check"): (
        "decides which shadow rows a read shows (`_admission`), not a namespace the call acts "
        "on, and keeps none of its checks (`handler_checks_unnoted`); where a write's answer "
        "carries shadow rows, a repeat serves the same caller what it was shown (the security "
        "page names this under What this leaves)"
    ),
    ("server/auth/namespace_labels.py", "apart_from_request"): (
        "builds the scope a write's citation reads a cited namespace's shadow under "
        "(`citing`), which decides which cited rows the write's label takes, and the scopes "
        "of search validation's private read (`pg_validation._read_apart`), which decide "
        "which hits fill the places of hidden ones, not a namespace the call acts on, and "
        "keeps none of their checks (`handler_checks_unnoted`), so none depends on a row the "
        "caller may not read; it admits nobody"
    ),
    ("server/insights/app/audit_pages.py", "decided"): (
        "decides which of the rows an audit page reads it serves, not a namespace the call "
        "acts on, and keeps none of its checks (`handler_checks_unnoted`); the page's answer "
        "checks the rows it serves again"
    ),
    ("server/knowledge/app/link_targets.py", "_held_check"): (
        "`readable_rows` records the viewer check with `note_admitted` only for a namespace "
        "with a target the caller can read"
    ),
    ("server/memory/app/id_namespace.py", "apart_blocks"): (
        "the lookup builds scopes even for holders the caller cannot reach. The read that "
        "serves the row builds its scope again and records its checks"
    ),
    ("server/auth/namespace_labels.py", "_readable_lapsing"): (
        "decides which places a lapse preview lists, not a namespace the call acts on, and "
        "keeps none of its checks (`handler_checks_unnoted`); dry runs of `grants.revoke`, "
        "`grants.create` and `code.repo.set_access`, unconfirmed `public` previews of "
        "`grants.create` (`keeps_answer`), and first-`public` previews of "
        "`code.repo.set_access` (`request_work.note_unkept_answer`) keep no stored answer, "
        "and a confirmed `grants.create` of `public` keeps its replay so retries do not fail "
        "the hash check (the security page names this under What this leaves)"
    ),
    ("server/auth/namespace_labels.py", "_spellings"): (
        "reads the spellings the caller may be named by in an open publication request; it "
        "admits nobody (`requested` checks each request)"
    ),
    ("server/auth/reach.py", "_person_reach"): (
        "reads what the person a request's audience names reads, which narrows the request "
        "(`authz._audience_step`); it admits nobody"
    ),
    ("server/auth/sharing.py", "person_role"): (
        "reads the grants of a person who is not calling, a connected source's owner, for a "
        "sync pass (`source_covering._owner_reads`); it admits no caller"
    ),
    ("server/auth/sharing.py", "_claim_limits"): (
        "reads the token's claim alone (`authz.names_namespace`) for the limits it sets"
    ),
    ("server/auth/sharing.py", "_grant_maps"): (
        "reads the grant maps the collection rule judges by: the gate asks the rule for a "
        "collection (`sharing.check`, inside `authz._check_caller`), and a handler through the "
        "sharing reads this scan does not see (`sharing.readable`, `sharing.roles`)"
    ),
    ("server/transport/mcp_auth.py", "_not_accessible_result"): (
        "calls `sharing.claim_cap`, which shares only its name with `authz.claim_cap` and "
        "words a refusal"
    ),
    ("server/code/app/repos.py", "_inherited_roles"): (
        "reads the grants `code.repos` hands its gate (`_listing_gate`), whose "
        "`check_authorized` notes what it admits"
    ),
    ("server/identity/app/caller_home.py", "_provisioned"): (
        "names the personal namespace the gate would provision, which the `CachedGate` it is "
        "handed to decides and notes"
    ),
    ("server/tracker/app/sources.py", "_creator_grants"): (
        "words the roles of `tracker.source.list`, a read-only listing, which stores no answer"
    ),
    ("server/insights/app/admin_routes.py", "admin_namespace_adopt"): (
        "decides the namespace adoption route, which is no op and stores no answer"
    ),
    # An org admin's own authority over its org (`authz.org_reach`, `authz.org_admin_of`).
    ("server/code/app/repo_admin.py", "_require_reach_admin"): _OWN_ROLE,
    ("server/code/app/repo_admin.py", "may_turn_on_inheritance"): _OWN_ROLE,
    ("server/code/app/repo_audience.py", "validate_change"): _OWN_ROLE,
    ("server/erasure/app/count_state.py", "reader"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "_administers_any"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "_authorize_status_read"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "_erasure_list"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "_export_shown"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "_list_scope"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "_reads_unnamed"): _OWN_ROLE,
    ("server/erasure/app/handlers.py", "handle_erasure_request"): _OWN_ROLE,
    ("server/erasure/app/hold_waits.py", "_withheld"): _OWN_ROLE,
    ("server/erasure/app/hold_waits.py", "admin_namespaces"): _OWN_ROLE,
    ("server/erasure/app/hold_waits.py", "hold_fields"): _OWN_ROLE,
    ("server/erasure/app/hold_waits.py", "holds_partial"): _OWN_ROLE,
    ("server/erasure/app/person_export.py", "_view"): _OWN_ROLE,
    ("server/erasure/app/person_export.py", "person"): _OWN_ROLE,
    ("server/erasure/app/speaker_authz.py", "_admitted"): _OWN_ROLE,
    ("server/erasure/app/speaker_preview.py", "_left_outside"): _OWN_ROLE,
    ("server/erasure/app/speaker_preview.py", "_may_erase"): _OWN_ROLE,
    ("server/erasure/app/speaker_preview.py", "authorized_namespaces"): _OWN_ROLE,
    ("server/erasure/app/speaker_preview.py", "speaker_preview"): _OWN_ROLE,
    ("server/erasure/app/speaker_saga.py", "authorize"): _OWN_ROLE,
    ("server/identity/app/credentials.py", "org_wide"): _OWN_ROLE,
    ("server/identity/app/delegation.py", "_opt_out"): _OWN_ROLE,
    ("server/identity/app/delegation.py", "_org_admin_person"): _OWN_ROLE,
    ("server/identity/app/delegation.py", "_revoker"): _OWN_ROLE,
    ("server/identity/app/delegation.py", "handle_delegation_list"): _OWN_ROLE,
    ("server/identity/app/label_settings.py", "_require_org_admin"): _OWN_ROLE,
    ("server/identity/app/org_owner.py", "_setter"): _OWN_ROLE,
    ("server/identity/app/org_public_grants.py", "handle_org_set_public_grants"): _OWN_ROLE,
    ("server/identity/app/orgs.py", "_deleter"): _OWN_ROLE,
    ("server/identity/app/public_grant.py", "handle_public_grant"): _OWN_ROLE,
    ("server/insights/app/cost.py", "_org_admin"): _OWN_ROLE,
    ("server/knowledge/app/consolidate.py", "_require_admin"): _OWN_ROLE,
    ("server/knowledge/app/legal_holds.py", "_org_wide_scope"): _OWN_ROLE,
    ("server/knowledge/app/source_health.py", "handle_knowledge_source_list_org"): _OWN_ROLE,
    ("server/knowledge/app/sources.py", "_require_org_admin"): _OWN_ROLE,
    ("server/knowledge/app/sources.py", "_require_registrant_or_org_admin"): _OWN_ROLE,
    ("server/live/app/sources.py", "_org_admin"): _OWN_ROLE,
    ("server/memory/app/labels.py", "reach_plan"): _OWN_ROLE,
    ("server/transport/gates.py", "_admits_own_org_admin"): _OWN_ROLE,
}


def _unnoted_callers(root: Path = _SERVER) -> set[tuple[str, str]]:
    """Each (file, function) of a module under `root`, the server package, but `authz`
    that refers to one of `_SCANNED`, calling it or passing it on: as an attribute of a
    module (`authz.claims_reach`), or by the name it imports it under, an alias included.
    An auth module that asks a check of `authz` or reads a grant for a handler, as a
    handler does, bypasses the note `check_authorized` makes. A name, not a resolved
    reference: an attribute that shares one with another module's function is found too."""
    found: set[tuple[str, str]] = set()
    authz_path = root / _AUTHZ.relative_to(_SERVER)
    for path in sorted(root.rglob("*.py")):
        text = path.read_text()
        if path == authz_path or not any(name in text for name in _SCANNED):
            continue
        tree = ast.parse(text)
        imports = [n for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom)]
        # each name an import binds, and the scanned name it binds, if any
        bound = {
            alias.asname or alias.name.split(".")[0]: alias.name
            for node in imports
            for alias in node.names
        }
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if not isinstance(getattr(node, "ctx", None), ast.Load):
                    continue
                if isinstance(node, ast.Name):
                    name = bound.get(node.id, "")
                elif isinstance(node, ast.Attribute):
                    owner = node.value
                    while isinstance(owner, ast.Attribute):
                        owner = owner.value
                    # of an imported module, never of `self` or another value
                    name = node.attr if isinstance(owner, ast.Name) and owner.id in bound else ""
                else:
                    continue
                if name in _SCANNED:
                    found.add((f"server/{path.relative_to(root).as_posix()}", func.name))
    return found


def test_every_function_that_decides_with_a_check_that_keeps_nothing_is_listed() -> None:
    """Fails when a function `_unnoted_callers` finds is not listed with why, or when a
    listed one is gone. Whoever adds a call it finds notes the check (`authz.note_admitted`),
    sets `replays=False` on the op, or lists the function here with the reason its stored
    answer records no check of it, or which function notes its verdict.

    The scan reads, by name, each reference a function of a module but `authz` makes to a
    scanned name, called or passed on (`functools.partial(authz.claims_reach, ...)`,
    `reach=authz.claims_reach`), as an attribute of an imported module or by the name an
    import binds (`from server.auth.authz import restricted_verdict as rv`). It does not see
    one reached otherwise: through a name bound outside the function (`reach =
    authz.claims_reach` at module level), through `getattr` with the name as a string,
    through a module bound to a variable, or as a method of a value: the checks of a local
    `gate` that run on its token with its own reach lowered, which is not the request's
    token and so keeps nothing (`CachedGate.admits_without_reach`,
    `CachedGate.verdict_without_reach`), are not found. It does not follow a call into
    another function: a handler that admits through a function it finds is not found itself.
    The scan includes `authz.org_reach`. It misses a handler that admits by a platform
    role (`authz.is_platform_admin`, `authz.require_platform_admin`), by the token's
    own role map or write claim
    (`effective_role`, `can_write`), by the sharing reads (`sharing.readable`,
    `sharing.roles`), by `agents.owns`, by a collection's `owner`, by a rule of the
    namespace (the join rule of `namespace.join`), by a grant map read through
    `CachedGate.grants` or by a statement of its own on `loom.namespace_grants`."""
    assert _unnoted_callers() == set(_UNNOTED_CALLERS)


# A stand-in server package for `_unnoted_callers`, each module by its path.
_STAND_IN = {
    # Reads a grant map, which the scan would find outside `authz`.
    "auth/authz.py": (
        "from server.core import grant_cache\n"
        "async def _check_caller(*a):\n"
        "    pass\n"
        "async def check_authorized(o, s, *a):\n"
        "    await grant_cache.grant_map(o, s)\n"
        "    await _check_caller(*a)\n"
    ),
    # Asks the caller's own check for a handler.
    "auth/permit.py": (
        "from server.auth import authz\nasync def by_check(a):\n    await authz._check_caller(a)\n"
    ),
    # Admits by a grant read, or by a private step of the gate, and not `_check_caller`.
    "auth/second.py": (
        "from server.auth import authz\n"
        "async def by_grant(o, n, s):\n"
        "    return await authz.read_grant_role(o, n, [s])\n"
    ),
    "auth/private.py": (
        "import server.auth.authz\n"
        "async def by_step(a, r, o, n):\n"
        "    await server.auth.authz._check_restricted(a, r, o, n)\n"
    ),
    # Admits by a check imported under another name.
    "auth/aliased.py": (
        "from server.auth.authz import restricted_verdict as rv\n"
        "async def by_alias(a, o, n):\n"
        "    return await rv(a, o, n)\n"
    ),
    # Hands a check on uncalled, for another function to ask.
    "auth/passed.py": (
        "import functools\n"
        "from server.auth import authz\n"
        "def by_partial(a, o):\n"
        "    return functools.partial(authz.claims_reach, a, o)\n"
        "async def by_keyword(gate, n):\n"
        "    return await gate.admits(n, reach=authz.claims_reach)\n"
    ),
    # Calls a function of its own, and a method, that share a scanned name.
    "identity/app/namesake.py": (
        "def org_reach(a, o):\n"
        "    return True\n"
        "def by_local(a, o):\n"
        "    return org_reach(a, o)\n"
        "class Reader:\n"
        "    def by_method(self, a):\n"
        "        return self._check_caller(a)\n"
    ),
    # Reads the grant map itself.
    "core/direct.py": (
        "from server.core import grant_cache\n"
        "async def by_map(o, s, n):\n"
        "    return (await grant_cache.grant_map(o, s)).rank(n)\n"
    ),
    # Asks a check that notes its verdict inside a block that keeps none.
    "memory/app/unkept.py": (
        "from server.auth import authz\n"
        "from server.core import request_work\n"
        "async def unkept(o, n):\n"
        "    with request_work.handler_checks_unnoted():\n"
        "        return await authz.row_in_scope(o, n)\n"
    ),
    # Asks a check that notes its verdict.
    "memory/app/noted.py": (
        "from server.auth import authz\n"
        "async def noted(o, n):\n"
        "    return await authz.row_in_scope(o, n)\n"
    ),
}


def test_the_scan_finds_each_admission_outside_the_gate_that_keeps_nothing(
    tmp_path: Path,
) -> None:
    """Fails when `_unnoted_callers` misses, in a stand-in server package, a function
    outside the handler packages that admits by a grant read or a private step of the gate
    rather than `_check_caller`, by a check imported under another name, or one that hands
    a check on uncalled; one that reads a grant map itself; or a handler that asks a check
    inside a block that keeps none (`request_work.handler_checks_unnoted`). Fails when it
    finds a check that notes its verdict, a call inside `authz`, or a function of a module's
    own or a method that shares a scanned name. Fails also when a name it looks for is not
    defined in the module `_SCANNED` names, or a private function `_DECIDES_NOTHING` lists
    is not one of `authz`, or when one bound by assignment (`_check_claims`) is not scanned:
    a check renamed there would leave the scan blind to its callers, and a stale entry would
    hide a new function of the same name."""
    for name, text in _STAND_IN.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    assert _unnoted_callers(tmp_path) == {
        ("server/auth/permit.py", "by_check"),
        ("server/auth/second.py", "by_grant"),
        ("server/auth/private.py", "by_step"),
        ("server/auth/aliased.py", "by_alias"),
        ("server/auth/passed.py", "by_partial"),
        ("server/auth/passed.py", "by_keyword"),
        ("server/core/direct.py", "by_map"),
        ("server/memory/app/unkept.py", "unkept"),
    }
    assert set(_DECIDES_NOTHING) <= _AUTHZ_PRIVATE
    assert "_check_claims" in _DECIDES_UNNOTED
    for module in set(_SCANNED.values()):
        assert {n for n, m in _SCANNED.items() if m == module} <= _top_level_names(module), module
