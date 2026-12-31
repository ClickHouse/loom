"""`stewardship.get`, `stewardship.assign` and `stewardship.review` read one target's rows of
`loom.stewardship_events` (`store.target_events`), and its head only when the target is
assigned. A target whose head the caller's label scope hides answers as a key nobody
assigned, and the head read that finds it hidden holds the request's store figures back.
So each op decides those figures before it reads the target's rows, by the scope the
namespace's targets are judged by (`request_work.withhold_store_parts_under`), whatever it
finds; the rows read are also those of any target that shares their granule, a hidden one
included. A scope whose condition reads a label column holds them back whatever this
replica knows yet of the org's labels, and under the plain filter the org decides: an org
with no label set and no removal entry keeps its figures.

A defect these fail on: an op whose `Server-Timing`, or whose answer, tells a hidden
assigned target from a key nobody assigned; an op that sends its first statement before it
decides; and one that holds the figures back in an org that holds no labelled row.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.app import document_reads
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipGetInput,
    StewardshipReviewInput,
)
from server.memory.app import stewardship as app
from server.memory.store import reads
from server.memory.store import stewardship as store
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
ENTRY = "r1#0:default_label"
ANA = "ana@example.com"
PERSON = principal("writer", org=ORG, namespaces=(NS,), subject=ANA, service_account=False)
# A target as the helpers address it: (target_kind, target_key, agent).
Target = tuple[str, str, str]
MEMORY: Target = ("memory", "k", "a")
DOCUMENT: Target = ("document", "handbook/a.md", "-")
NAMESPACE: Target = ("namespace", "", "-")

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))


def _hidden_row(scope: LabelScope) -> dict[str, Any]:
    """The memory row at the target's key `scope` leaves out, as the label heads read
    takes it: the shadow's row of label set 2, or the namespace's row that carries a
    removal the reader does not hold."""
    in_shadow = bool(scope.shadows)
    return {
        "org": ORG,
        "namespace": SHADOW if in_shadow else NS,
        "agent": MEMORY[2],
        "user_id": "-",
        "session_id": "-",
        "memory_key": MEMORY[1],
        "version": 2,
        "input_namespaces": [NS] if in_shadow else [],
        "label_set_id": 2 if in_shadow else 0,
        "reach_removed": [] if in_shadow else [ENTRY],
        "actor": "agent:x",
        "tombstoned_at": None,
        "source_trace": "",
    }


def _assigned(target: Target) -> dict[str, Any]:
    """The target's `assign` row, as `target_events` selects it."""
    return {
        "target_kind": target[0],
        "event": "assign",
        "at": datetime(2026, 1, 1),
        "steward": ANA,
        "review_every_days": 90,
        "result": "",
        "sha256": "",
        "target_version": 0,
        "actor": "human:bo@example.com",
        "target_revision": -1,
    }


class _TargetCH:
    """A ClickHouse client over one target: its stewardship rows (`events`) and the memory
    rows at its key the caller is not served (`hidden`), which the head read's label
    condition drops and the label heads read takes. A statement reads 4 kB a row it takes
    and 4 kB more, folded into the request as the client folds a statement's summary;
    `held` says whether the request held its figures back when each statement was sent."""

    def __init__(self, events: list[dict[str, Any]], hidden: list[dict[str, Any]]) -> None:
        self.events, self.hidden = events, hidden
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        rows: list[dict[str, Any]] = []
        if "loom.stewardship_events" in sql:
            rows, read = list(self.events), len(self.events)
        elif "label_set_id, reach_removed, actor" in sql:
            rows, read = list(self.hidden), len(self.hidden)
        else:
            read = len(self.hidden)
        request_work.note_ch_summary(
            {"read_rows": read + 1, "read_bytes": 4096 * (read + 1), "elapsed_ns": 1_000_000}
        )
        return rows


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    def install(possible: bool) -> None:
        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ClickHouse authority, on a fleet whose every replica records stewardship. The
    label note of a document target an assign reads no head of is the knowledge plane's,
    with its own hold (`test_label_judged_heads_figures.py`): it reads nothing here."""

    async def fleet_at(_ch: object, required: int) -> bool:
        return True

    async def note_documents(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(app, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    monkeypatch.setattr(document_reads, "note_documents", note_documents)


def _of(target: Target) -> dict[str, Any]:
    kind, key, agent = target
    return {"org": ORG, "namespace": NS, "target_kind": kind, "target_key": key, "agent": agent}


async def _get(target: Target) -> Any:
    return await app.handle_stewardship_get(StewardshipGetInput(**_of(target)))


async def _unname(target: Target) -> Any:
    """An assign that names nobody: a key nobody assigned changes nothing."""
    return await app.handle_stewardship_assign(StewardshipAssignInput(**_of(target), steward=""))


async def _review(target: Target) -> Any:
    review = StewardshipReviewInput(**_of(target), result="confirmed", if_match_sha256="a" * 64)
    with acting_as(PERSON):
        return await app.handle_stewardship_review(review)


OPS: dict[str, Callable[[Target], Awaitable[Any]]] = {
    "stewardship.get": _get,
    "stewardship.assign": _unname,
    "stewardship.review": _review,
}


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _run(
    op: str, target: Target, ch: _TargetCH, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, str]:
    """The answer, or the refusal by its type and message, of `op` on `target` over `ch`,
    and the request's `Server-Timing`."""
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    with _request():
        try:
            answer: Any = (await OPS[op](target)).model_dump()
        except LoomServerError as e:
            answer = (type(e).__name__, e.message.replace(target[1], "<key>"))
        return answer, server_timing_header(1, narrowed=False)


@pytest.mark.usefixtures("fleet")
@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
@pytest.mark.parametrize(
    "possible", [True, False], ids=["org check saw a label", "org check saw none yet"]
)
async def test_a_hidden_assigned_target_answers_and_times_as_a_key_nobody_assigned(
    op: str,
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key nobody assigned is answered from its stewardship rows alone; an assigned
    target whose memory the scope hides goes on to its head read, which finds it hidden.
    The two answer alike, and `Server-Timing` is the same: the figures are held back
    before the first statement, in both worlds."""
    scope_of(scope)
    org_labels(possible)
    worlds = {
        "nobody assigned": _TargetCH([], []),
        "assigned, hidden": _TargetCH([_assigned(MEMORY)], [_hidden_row(scope)]),
    }
    seen = {case: await _run(op, MEMORY, ch, monkeypatch) for case, ch in worlds.items()}
    assert seen["nobody assigned"] == seen["assigned, hidden"]
    assert seen["nobody assigned"][1] == "app;dur=1"
    # the hidden target's head was read, and found hidden
    assert len(worlds["assigned, hidden"].held) > len(worlds["nobody assigned"].held)
    for case, ch in worlds.items():
        assert ch.held and all(ch.held), (case, ch.held)


@pytest.mark.usefixtures("fleet")
@pytest.mark.parametrize("op", ["stewardship.get", "stewardship.review"])
@pytest.mark.parametrize("target", [MEMORY, DOCUMENT], ids=["memory", "document"])
async def test_the_target_read_decides_before_its_first_statement(
    op: str,
    target: Target,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key nobody assigned is answered after its stewardship rows alone, so that read is
    the one statement, and it is sent with the figures already held back, for a document
    target as for a memory."""
    scope_of(READS_A_SET)
    org_labels(False)
    ch = _TargetCH([], [])
    _, timing = await _run(op, target, ch, monkeypatch)
    assert (ch.held, timing) == ([True], "app;dur=1")


# Each op and a target it reads: the namespace takes no review, which is refused unread.
READ_TARGETS = [
    (op, target)
    for op in sorted(OPS)
    for target in (MEMORY, DOCUMENT, NAMESPACE)
    if (op, target) != ("stewardship.review", NAMESPACE)
]


@pytest.mark.usefixtures("fleet")
@pytest.mark.parametrize(
    ("op", "target"), READ_TARGETS, ids=[f"{op} {target[0]}" for op, target in READ_TARGETS]
)
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_plain_filter_decides_by_the_org_check(
    op: str,
    target: Target,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read at the target's key prefix reads its granule whole, the rows of any target
    of the namespace sorted beside it included, the namespace's own row too: the figures
    are held back where the org may hold a labelled row, and kept where it holds none."""
    scope_of(PLAIN)
    org_labels(possible)
    ch = _TargetCH([], [])
    _, timing = await _run(op, target, ch, monkeypatch)
    assert ch.held and set(ch.held) == {possible}, ch.held
    assert ("ch;" not in timing) is possible, timing


def _assigns(*targets: Target) -> str:
    """One insert of an `assign` row of each target: one part, whose granule holds them all."""
    values = ", ".join(
        f"('{ORG}', '{NS}', '{kind}', '{key}', '{agent}', '2026-01-01 00:00:00', 'assign', "
        f"'{ANA}', {0 if kind == 'namespace' else 90}, 'human:bo')"
        for kind, key, agent in targets
    )
    return (
        "INSERT INTO loom.stewardship_events (org, namespace, target_kind, target_key, agent, "
        f"at, event, steward, review_every_days, actor) VALUES {values}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("target", [MEMORY, NAMESPACE], ids=lambda t: t[0])
async def test_an_assigned_target_beside_grows_the_rows_the_target_read_reads(
    target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why every target's read decides, the namespace's own and a key nobody assigned:
    run on clickhouse-local over the production table, the statement reads one more row
    with another target's assignment in the namespace, a target whose memory the caller
    may not read, than without it, and answers the same."""
    ch = RecordingCH(strict=False)
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    await store.target_events(ORG, NS, *target, 1)
    (call,) = ch.calls
    other: Target = ("memory", "hidden/key", "x")
    answers, read = {}, {}
    for case, rows in {
        "alone": [NAMESPACE],
        "beside an assigned target": [NAMESPACE, other],
    }.items():
        setup = [ddl("stewardship_events"), _assigns(*rows)]
        with tempfile.TemporaryDirectory() as path:
            answers[case], read[case] = rows_read(
                call.sql, call.params, path=Path(path), setup=setup
            )
    assert answers["alone"] == answers["beside an assigned target"]
    assert read["beside an assigned target"] > read["alone"], read
