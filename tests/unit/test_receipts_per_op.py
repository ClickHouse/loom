# ruff: noqa: F811 — the `written` and `private_written` fixtures are imported from
# test_read_receipts and named in signatures
"""Who read and for whom, on every receipted op: each receipt of an answer names the bot
behind the call, the person it read for and the audience its answer was served for, with
the source, leg and credential mode of its item. Through each registered op's own
handler, its read stood in, for a person's own read, a bot's own read, a bot reading under
a person's delegation and a trusted caller acting for a person on a bot's behalf. The op's
ledger row names the same bot and audience."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import aliases, reach, unmapped_person
from server.auth.jwt import AuthInfo
from server.core import instances, request_work
from server.identity.domain.read_scope import pinned_user
from server.live.domain import digests
from server.live.domain.model import LegResult
from server.memory.app import after_write
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import LIVE_ITEM, LIVE_OP
from server.observability import ledger
from server.settings import settings
from tests.unit.bot_auth_shapes import auth_shapes, person
from tests.unit.test_read_receipts import (  # noqa: F401 — fixture reuse
    RECEIPTED,
    _answers,
    _receipts_wrapper,
    private_written,
    written,
)

# A row's (kind, source_id, leg, credential_mode).
Row = tuple[str, str, str, str]

_PARAMS = {"region": "eu-west"}
# A live leg's one item-shaped hit, read under the delegated person's own credential.
_LEG = LegResult(
    id="call-1",
    namespace="n",
    registration_id="src-live",
    source_name="warehouse",
    engine="clickhouse",
    operation_id="orders_by_region",
    credential_mode="obo",
    state="searched",
    reason=None,
    rows=1,
    bytes=90,
    locators=("n/warehouse/a",),
    params_digest=digests.params_digest(_PARAMS),
    digest=digests.op_digest("orders_by_region", _PARAMS),
)
_LIVE: list[Row] = [(LIVE_OP, "src-live", "live", "obo"), (LIVE_ITEM, "src-live", "live", "obo")]


@dataclasses.dataclass(frozen=True)
class Case:
    """A receipted op's input, the answer its read is stood in by, the notes that read
    makes, and the rows its receipts must hold, in order."""

    input: Any
    answer: Any
    note: Callable[[], None]
    rows: list[Row]


def _cases() -> dict[str, Case]:
    """Each op's answer of `test_read_receipts`, whose items are Loom's own copies, read
    under the reader's grants with no upstream credential. The two ops that read a live
    source serve a live leg beside them, `live.query` serves that leg alone, and the
    document list names its document's source."""
    cases = {
        name: Case(input, answer, note, [(receipt[0], "", "indexed", "") for receipt in expected])
        for name, (input, answer, note, expected) in _answers().items()
    }
    for name in ("search.query", "knowledge.search", "live.query"):
        case = cases[name]
        case.answer._live_legs = (_LEG,)
        stored = [] if name == "live.query" else case.rows
        cases[name] = dataclasses.replace(case, rows=stored + _LIVE)
    listed = cases["knowledge.list"]
    entry = listed.answer.rows[0]
    entry._receipt = entry._receipt._replace(source_id="src-docs")
    cases["knowledge.list"] = dataclasses.replace(
        listed, rows=[(kind, "src-docs", leg, mode) for kind, _, leg, mode in listed.rows]
    )
    return cases


CASES = _cases()

PERSON = "u1@example.com"
# Each reader: its token, and the audience its request names ('' for none).
_READERS: dict[str, tuple[AuthInfo, str]] = {
    "person": (person(), ""),
    "bot": (auth_shapes("b1")["own"], ""),
    "delegated": (auth_shapes("b1")["delegation"], f"user:{PERSON}"),
    "acting_for": (auth_shapes("b1")["acting_for"], ""),
}
# What each reader's receipts name: (actor, bot, person, audience). A person audience is
# recorded by login handle, and the person read as is then too.
_NAMED: dict[str, tuple[str, str, str, list[str]]] = {
    "person": (PERSON, "", PERSON, []),
    "bot": ("sa:b1", "b1", "", []),
    "delegated": (PERSON, "b1", "u1", ["user:u1"]),
    "acting_for": (PERSON, "b1", PERSON, []),
}


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's person `u1`, signed in as `u1@example.com`, and a fleet that records an
    audience."""

    async def _owner(_org: str, name: str) -> str | None:
        return "u1" if name == PERSON else None

    async def _canonical(_org: str, subject: str) -> str:
        return subject.split("@")[0]

    async def _fleet(_migration: int) -> bool:
        return True

    monkeypatch.setattr(aliases, "verified_owner", _owner)
    monkeypatch.setattr(aliases, "canonical_subject", _canonical)
    monkeypatch.setattr(instances, "fleet_at_cached", _fleet)


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    auth: AuthInfo,
    audience: str,
    unmapped: str = "",
    mirrored: bool = False,
) -> ledger.TurnIdentity:
    """Run the registered op `name` as `auth`, with `unmapped` as its
    `X-Loom-Unmapped-Person` and its reach resolved from `audience`, each bound as the
    HTTP transport binds it, its read stood in by its case and reading a mirror when
    `mirrored`; the turn its ledger row records."""
    from server.auth import context as auth_context
    from server.memory.store import served
    from server.operations.registry import OPERATIONS_BY_NAME

    case = CASES[name]

    async def _read(_input: Any) -> Any:
        case.note()
        if mirrored:
            assert request_work.mark_mirrored()
        return case.answer

    async def _no_served_rows(*_a: Any, **_kw: Any) -> int:
        return 0

    monkeypatch.setattr(served, "record_served", _no_served_rows)
    monkeypatch.setattr(auth_context, "current_auth", lambda: auth)
    handler = OPERATIONS_BY_NAME[name].handler
    monkeypatch.setattr(_receipts_wrapper(handler), "__wrapped__", _read)

    async def _go() -> ledger.TurnIdentity:
        unmapped_person.bind(auth, unmapped)
        bound = await reach.resolve(
            auth, "o", field=audience, header=None, content=True, pinned=bool(pinned_user(auth))
        )
        work = request_work.bind(request_work.begin()) if mirrored else contextlib.nullcontext()
        with work, reach.bound(bound):
            assert await handler(case.input) is case.answer
            turn = ledger.turn_identity()
        await after_write.drain()
        return turn

    return asyncio.run(_go())


def test_every_receipted_op_has_a_case() -> None:
    assert set(CASES) == RECEIPTED


@pytest.mark.usefixtures("directory")
@pytest.mark.parametrize("identity", sorted(_READERS))
@pytest.mark.parametrize("name", sorted(CASES))
def test_each_receipt_names_the_reader(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    name: str,
    identity: str,
) -> None:
    """One row per item the answer carried, each naming the reader: no bot on a person's
    own read and no person on a bot's own; the bot and the person read as or for on a
    delegated or acting-for read; the audience as addressed. The ledger row names the
    same bot and audience."""
    turn = _serve(monkeypatch, name, *_READERS[identity])
    rows = [row for batch in written for row in batch]
    assert [(r["kind"], r["source_id"], r["leg"], r["credential_mode"]) for r in rows] == (
        CASES[name].rows
    )
    actor, bot, reader, audience = _NAMED[identity]
    assert {(r["actor"], r["bot"], r["person"], tuple(r["audience"])) for r in rows} == {
        (actor, bot, reader, tuple(audience))
    }
    assert (turn.bot, [turn.audience] if turn.audience else []) == (bot, audience)


@pytest.mark.usefixtures("directory")
@pytest.mark.parametrize("identity", sorted(_READERS))
def test_a_mirrored_answer_names_the_reader_in_the_private_store(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    private_written: list[list[dict[str, Any]]],
    identity: str,
) -> None:
    """An answer of a request that read a mirror goes to the private store, its rows
    naming the same reader."""
    _serve(monkeypatch, "memory.get", *_READERS[identity], mirrored=True)
    assert written == []
    rows = [row for batch in private_written for row in batch]
    actor, bot, reader, audience = _NAMED[identity]
    assert [(r["actor"], r["bot"], r["person"], list(r["audience"])) for r in rows] == [
        (actor, bot, reader, audience)
    ]


def test_an_unmapped_person_wins_over_the_reach(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """A trusted caller acting as itself reads as its own person; naming an upstream user
    with no Loom account makes that user the receipt's person."""
    caller = dataclasses.replace(person(), subject="gateway")
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    _serve(monkeypatch, "memory.get", caller, "")
    _serve(monkeypatch, "memory.get", caller, "", unmapped="U0ACME42")
    assert [(r["actor"], r["bot"], r["person"]) for rows in written for r in rows] == [
        ("gateway", "", "gateway"),
        ("gateway", "", "unmapped:U0ACME42"),
    ]


@pytest.mark.parametrize(
    ("identity", "named"),
    [
        ("person", ("", PERSON)),
        ("bot", ("b1", "")),
        ("delegated", ("b1", PERSON)),
        ("acting_for", ("b1", PERSON)),
    ],
)
def test_where_no_reach_is_bound_the_person_is_the_tokens(
    monkeypatch: pytest.MonkeyPatch, identity: str, named: tuple[str, str]
) -> None:
    """A read that binds no reach names the person the token reads as or for, and no
    audience; a service account's own read names no person."""
    from server.auth import context as auth_context

    auth, _ = _READERS[identity]
    monkeypatch.setattr(auth_context, "current_auth", lambda: auth)
    got = rr.receipt_reader(SimpleNamespace(org="o"))
    assert (got.bot, got.person, got.audience) == (*named, ())
    monkeypatch.setattr(auth_context, "current_auth", lambda: None)
    got = rr.receipt_reader(SimpleNamespace(org="o"))
    assert (got.bot, got.person, got.audience) == ("", "", ())
