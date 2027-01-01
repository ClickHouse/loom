"""`stewardship.get`, `stewardship.assign` and `stewardship.review` read one target's rows of
`loom.stewardship_events` (`store.target_events`), and its head only when the target is
assigned. A target whose head the caller's label scope hides answers as a key nobody
assigned, and the head read that finds it hidden holds the request's store figures back.
So each op decides those figures before it reads the target's rows, by the request's scope
of the namespace (`request_work.withhold_store_parts_under`), whatever it finds; the rows
read are also those of any target that shares their granule, a hidden one included. A
scope whose condition reads a label column holds them back whatever this replica knows yet
of the org's labels, one that reads it only for the version an open publication request
lets in among them, as a document's head read judges by it; under the plain filter the
org decides: an org with no label set and no removal entry keeps its figures.
`stewardship.list` reads every item's row (`store.namespace_state`), then each item's
head, and decides by the same scope before its first read, as does `knowledge.list` with
`mine`, which derives the same items.

A defect these fail on: an op whose `Server-Timing`, or whose answer, tells a hidden
assigned target from a key nobody assigned; a list whose `Server-Timing` tells a namespace
whose one item is hidden from one with no item; an op, a `mine` list among them, that
sends its first statement before it decides; and one that holds the figures back in an
org that holds no labelled row.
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
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import copy_freshness, document_reads
from server.knowledge.store import documents
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipGetInput,
    StewardshipListInput,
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
REQUESTED_ID = "00000000-0000-0000-0000-0000000000a1"
PERSON = principal("writer", org=ORG, namespaces=(NS,), subject=ANA, service_account=False)
# A target as the helpers address it: (target_kind, target_key, agent).
Target = tuple[str, str, str]
MEMORY: Target = ("memory", "k", "a")
DOCUMENT: Target = ("document", "handbook/a.md", "-")
NAMESPACE: Target = ("namespace", "", "-")

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, no shadow's set but the version of
# another row its open publication request lets in, and none of these.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, org=ORG)
REQUESTS_ONE = LabelScope(
    targets=(NS,),
    requested={SHADOW: (label_scope.RequestedRow(REQUESTED_ID, 3, "b" * 64, NS),)},
    org=ORG,
)
PLAIN = LabelScope(targets=(NS,))
HIDING = [READS_A_SET, LEAVES_REMOVED_OUT, REQUESTS_ONE]
HIDING_IDS = ["reads a set", "leaves removed rows out", "requests a version"]


def _hidden_row(scope: LabelScope) -> dict[str, Any]:
    """The memory row at the target's key `scope` leaves out, as the label heads read
    takes it: the namespace's row that carries a removal the reader does not hold, else
    the shadow's row of label set 2."""
    in_shadow = not scope.unheld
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
    """A ClickHouse client over one target: its stewardship rows (`events`), the memory
    rows at its key the caller is not served (`hidden`), which the head read's label
    condition drops and the label heads read takes, and the addresses of documents the
    caller is not served (`documents`), whose head read (`served_heads`) and label read
    (`documents.label_split`) it counts too. A statement reads 4 kB a row it takes and 4 kB
    more, folded into the request as the client folds a statement's summary; `held` says
    whether the request held its figures back when each statement was sent."""

    def __init__(
        self,
        events: list[dict[str, Any]],
        hidden: list[dict[str, Any]],
        documents: frozenset[str] = frozenset(),
    ) -> None:
        self.events, self.hidden, self.documents = events, hidden, documents
        self.held: list[bool] = []

    def _counted(self, read: int) -> None:
        self.held.append(request_work.store_parts_withheld())
        request_work.note_ch_summary(
            {"read_rows": read + 1, "read_bytes": 4096 * (read + 1), "elapsed_ns": 1_000_000}
        )

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if "loom.stewardship_events" in sql:
            rows, read = list(self.events), len(self.events)
        elif "label_set_id, reach_removed, actor" in sql:
            rows, read = list(self.hidden), len(self.hidden)
        else:
            read = len(self.hidden)
        self._counted(read)
        return rows

    async def served_heads(self, org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        """The served heads of `uris`: none of a document the caller is not served."""
        self._counted(len(self.documents))
        return {}

    async def label_split(
        self, org: str, ns: str, uris: list[str], **_: Any
    ) -> tuple[dict[str, Any], set[str]]:
        """The rows of `uris` the condition keeps, and the addresses it hides."""
        self._counted(len(self.documents))
        return {}, set(uris) & self.documents


def _world(
    target: Target,
    scope: LabelScope,
    *,
    assigned: bool,
    events: list[dict[str, Any]] | None = None,
) -> _TargetCH:
    """A key nobody assigned, or an assigned target whose memory or document `scope`
    hides, whose stewardship rows are `events`: by default its `assign` row, as
    `target_events` selects it."""
    if not assigned:
        return _TargetCH([], [])
    rows = [_assigned(target)] if events is None else events
    if target == MEMORY:
        return _TargetCH(rows, [_hidden_row(scope)])
    return _TargetCH(rows, [], frozenset({target[1]}))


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
    return await _timed(lambda: OPS[op](target), target[1], ch, monkeypatch)


async def _timed(
    call: Callable[[], Awaitable[Any]], key: str, ch: _TargetCH, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, str]:
    """The answer of `call` over `ch`, or its refusal by type and message with `key` left
    out, and the request's `Server-Timing`."""
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(document_reads, "served_heads", ch.served_heads)
    monkeypatch.setattr(documents, "label_split", ch.label_split)
    with _request():
        try:
            answer: Any = (await call()).model_dump()
        except LoomServerError as e:
            answer = (type(e).__name__, e.message.replace(key, "<key>"))
        return answer, server_timing_header(1, narrowed=False)


@pytest.mark.usefixtures("fleet")
@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize("target", [MEMORY, DOCUMENT], ids=["memory", "document"])
@pytest.mark.parametrize("scope", HIDING, ids=HIDING_IDS)
@pytest.mark.parametrize(
    "possible", [True, False], ids=["org check saw a label", "org check saw none yet"]
)
async def test_a_hidden_assigned_target_answers_and_times_as_a_key_nobody_assigned(
    op: str,
    target: Target,
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key nobody assigned is answered from its stewardship rows alone; an assigned
    target whose memory or document the scope hides goes on to its head read, which finds
    it hidden. The two answer alike, and `Server-Timing` is the same: the figures are held
    back before the first statement, in both worlds. A document's head read judges by the
    scope with the version an open publication request lets in, which reads a label
    column where the memory's, which leaves that version out, may not."""
    scope_of(scope)
    org_labels(possible)
    worlds = {
        "nobody assigned": _world(target, scope, assigned=False),
        "assigned, hidden": _world(target, scope, assigned=True),
    }
    seen = {case: await _run(op, target, ch, monkeypatch) for case, ch in worlds.items()}
    assert seen["nobody assigned"] == seen["assigned, hidden"]
    assert seen["nobody assigned"][1] == "app;dur=1"
    # the hidden target's head was read, and found hidden
    assert len(worlds["assigned, hidden"].held) > len(worlds["nobody assigned"].held)
    for case, ch in worlds.items():
        assert ch.held and all(ch.held), (case, ch.held)


@pytest.mark.usefixtures("fleet")
@pytest.mark.parametrize("op", ["stewardship.get", "stewardship.review"])
@pytest.mark.parametrize("target", [MEMORY, DOCUMENT], ids=["memory", "document"])
@pytest.mark.parametrize("scope", HIDING, ids=HIDING_IDS)
async def test_the_target_read_decides_before_its_first_statement(
    op: str,
    target: Target,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key nobody assigned is answered after its stewardship rows alone, so that read is
    the one statement, and it is sent with the figures already held back, for a document
    target as for a memory, under each scope that reads a label column."""
    scope_of(scope)
    org_labels(False)
    ch = _TargetCH([], [])
    _, timing = await _run(op, target, ch, monkeypatch)
    assert (ch.held, timing) == ([True], "app;dur=1")


def _listed(target: Target) -> dict[str, Any]:
    """The target's row of the namespace's items, as `namespace_state` selects it: assigned
    and never reviewed."""
    kind, key, agent = target
    return {
        "target_kind": kind,
        "target_key": key,
        "agent": agent,
        "steward": ANA,
        "review_every_days": 90,
        "assigned_by": "human:bo@example.com",
        "assigned_at": datetime(2026, 1, 1),
        "result": "",
        "sha256": "",
        "target_version": 0,
        "reviewed_by": "",
        "reviewed_at": datetime(1970, 1, 1),
        "target_revision": -1,
    }


@pytest.mark.usefixtures("fleet")
@pytest.mark.parametrize("target", [MEMORY, DOCUMENT], ids=["memory", "document"])
@pytest.mark.parametrize("scope", HIDING, ids=HIDING_IDS)
async def test_a_list_times_an_item_whose_target_is_hidden_as_no_item(
    target: Target,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`stewardship.list` reads the row of every item of the namespace, then its target's
    head, and leaves out an item whose memory or document the scope hides. It decides its
    figures before the first read by the scope a document's head is judged by, with the
    version an open publication request lets in, so a namespace whose one item is hidden
    answers and times as one with no item before this replica's org check has seen a
    label."""
    scope_of(scope)
    org_labels(False)
    worlds = {
        "no item": _TargetCH([], []),
        "a hidden item": _world(target, scope, assigned=True, events=[_listed(target)]),
    }

    async def listed() -> Any:
        return await app.handle_stewardship_list(StewardshipListInput(org=ORG, namespace=NS))

    seen = {case: await _timed(listed, target[1], ch, monkeypatch) for case, ch in worlds.items()}
    assert seen["no item"] == seen["a hidden item"]
    assert seen["no item"][1] == "app;dur=1"
    for case, ch in worlds.items():
        assert ch.held and all(ch.held), (case, ch.held)


class _Stop(Exception):
    """Ends a call at its read of the namespace's items."""


@pytest.mark.parametrize("scope", HIDING, ids=HIDING_IDS)
async def test_a_mine_list_decides_before_it_reads_the_items(
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`knowledge.list` with `mine` derives each namespace's items as `stewardship.list`
    does, and a list that finds nothing of the caller's reads no document after them: the
    figures are held back before the items are read, under each scope that reads a label
    column, before this replica's org check has seen a label."""
    scope_of(scope)
    org_labels(False)
    held: list[bool] = []

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *names]

    async def withheld(org: str, namespaces: Any, **_: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def items(*_: Any, **__: Any) -> list[dict[str, Any]]:
        held.append(request_work.store_parts_withheld())
        raise _Stop

    monkeypatch.setattr(document_reads, "readable_namespaces", named)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(store, "namespace_state", items)
    with _request(), pytest.raises(_Stop):
        await document_reads.handle_knowledge_list(
            KnowledgeListInput(org=ORG, namespace=NS, mine=True)
        )
    assert held == [True]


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
