"""namespace.worklist keys each item by the namespace its row is stored in, on
clickhouse-local against the real tables.

A labelled row is stored in its target's derived shadow (`naming.shadow_of`), and a
person's kept version there shares the shared row's identity and memory id. Each listed
item takes the trust fields, the kind state and the served reads of its own stored row: a
kept version and the shared one beside it each answer their own, and a row the caller may
not read (another person's kept version, a target row under a removal the caller does not
hold) is not listed and moves no other item's field, no count and no statement. A version
only an open publication request lets in is listed by a review kind alone, and takes no
trust field and no kind state.

The world: `d1` and `h1` each hold a shared row in `n` and the caller's kept version in
the shadow under set 7, with the same id. `d2` holds a shared row beside a version of set
9 an open publication request lets in, `d4` one beside another person's kept version of
set 8, and `x3` a row beside another writer's row of `n` carrying a removal the caller
does not hold. Every row waits as a stale verification, a kind that reports on the
namespace's rows.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import is_shadow, shadow_of
from server.identity.api.models_worklist import NamespaceWorklistInput, NamespaceWorklistOutput
from server.identity.app import namespace_worklist
from server.memory.app import decision_trust
from server.memory.app import worklist as worklist_app
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.worklist import KINDS, Caller
from server.observability import degradations
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_SHADOW = shadow_of("n")
# A removal entry of `n`'s rows the caller does not hold.
_REMOVED = "e1#4:everyone"
# The content hash every row stores, and the one its verification named.
_SHA = "c" * 64
_OLD = "d" * 64
_REFUTED = ["kind-status:refuted", "kind-status-by:writer"]
_SUPPORTED = ["kind-status:supported", "kind-status-by:writer"]
# A day inside the worklist's window, whatever day the test runs.
_DAY = "today() - 1"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


# The version of `d2` an open publication request names: set 9, the content `_SHA`.
_REQUESTED = RequestedRow(_id(4), 9, _SHA, "n")


def _row(
    key: str,
    n: int,
    *,
    namespace: str = "n",
    label: int = 0,
    agent: str = "bot",
    memory_type: str = "decision",
    tags: list[str] | None = None,
    removed: tuple[str, ...] = (),
    status: str = "active",
    actor: str = "",
    kept: str = "",
) -> str:
    """A live row of `key` with the id `_id(n)`, stored in `namespace` under the label set
    `label` by `actor`, whose verification names content it no longer holds: a stale
    verification while it is active. `kept` names the person whose kept version it is."""
    entries = ["r1#0"] if label else []
    if kept:
        entries.append(label_scope.kept_entry(kept))
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, content_sha256, verified_by, "
        "verified_sha256, label_set_id, input_namespaces, reach_removed, tags, updated_at, "
        f"actor) VALUES ('o', '{namespace}', '{agent}', '-', '-', '{key}', '{_id(n)}', "
        f"'{memory_type}', 'v', 1, '{status}', '{_SHA}', 'human:ben', '{_OLD}', {label}, "
        f"{entries!r}, {list(removed)!r}, {tags or []!r}, '2026-01-01 00:00:00', '{actor}')"
    )


def _record(
    n: int, key: str, maker: str, *, namespace: str = "n", label: int = 0, agent: str = "bot"
) -> str:
    """The active decision record `_id(n)` of `key` by `agent` (`bot`, the writer of every
    row, by default), naming `maker` as the decision maker, stored in `namespace` under the
    label set `label`."""
    entries = "['r1#0']" if label else "[]"
    people = json.dumps({"decision_maker": maker, "decision_maker_basis": "asserted"})
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name, "
        "memory_key, identity_agent, record_json, label_set_id, input_namespaces) VALUES "
        f"('{_id(n)}', 'o', '{namespace}', '{_id(0)}', 'decision', '{key}', '{agent}', "
        f"'{people}', {label}, {entries})"
    )


def _edge(n: int, key: str, *, namespace: str = "n") -> str:
    """The live lineage edge of the extractor's decision `key`, the row `_id(n)`, from a
    meeting, stored under `namespace`."""
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, user_id, session_id, "
        "memory_key, doc_namespace, source_uri, memory_id, origin, item_type, state, "
        f"version) VALUES ('o', '{namespace}', '{EXTRACTOR_AGENT}', '-', '-', '{key}', 'n', "
        f"'zoom://m', '{_id(n)}', 'meeting', 'meeting_transcript', 'live', 1)"
    )


def _served(n: int, reads: int, namespace: str = "n") -> str:
    """`reads` served reads of the row `_id(n)` stored in `namespace`, inside the window."""
    return (
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served, "
        f"last_at) VALUES ('o', '{namespace}', '{_id(n)}', 'a', {_DAY}, {reads}, "
        f"toDateTime({_DAY}))"
    )


# What the caller reads: the shared rows, its own kept versions, and its served reads.
_VISIBLE = (
    _row("d1", 1),
    _row("d1", 1, namespace=_SHADOW, label=7, kept="ann"),
    _row("h1", 2, memory_type="hypothesis", tags=_REFUTED),
    _row(
        "h1", 2, namespace=_SHADOW, label=7, memory_type="hypothesis", tags=_SUPPORTED, kept="ann"
    ),
    _row("d2", 4),
    _row("h3", 3, memory_type="hypothesis", tags=_REFUTED),
    _row("d4", 5),
    _row("x3", 6),
    _served(1, 1),
    _served(1, 3, _SHADOW),
    _served(4, 2),
    _served(5, 1),
    _served(6, 1),
)
# What the caller may not read, each beside a row it reads: the requested versions of
# `d2` and `h3`, another person's kept version of `d4`, and another writer's row of `x3`
# under a removal the caller does not hold. Each has served reads of its own.
_HIDDEN = (
    _row("d2", 4, namespace=_SHADOW, label=9),
    _row("h3", 3, namespace=_SHADOW, label=9, memory_type="hypothesis", tags=_SUPPORTED),
    _row("d4", 5, namespace=_SHADOW, label=8, kept="mal"),
    _row("x3", 7, agent="other", removed=(_REMOVED,)),
    _served(4, 5, _SHADOW),
    _served(5, 4, _SHADOW),
    _served(7, 7),
)


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin of `n` whose label scope reads set 7 of the shadow, holds an open
    publication request for `_REQUESTED`, and does not hold `_REMOVED`; only the memory-row
    kinds are counted, and no read receipt is kept."""
    scope = LabelScope(
        targets=("n",),
        unheld={"n": (_REMOVED,)},
        shadows={_SHADOW: (7,)},
        loaded={_SHADOW: frozenset({7, 8, 9})},
        requested={_SHADOW: (_REQUESTED, replace(_REQUESTED, memory_id=_id(3)))},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    async def admin(org: str, namespace: str) -> Caller:
        return Caller("admin", "ann")

    async def every_capture(org: str, namespace: str) -> None:
        return None

    async def nothing_cited(org: str, namespace: str, cap: int) -> tuple[list[Any], bool]:
        return [], False

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(worklist_app, "stale_citing", nothing_cited)
    monkeypatch.setattr(namespace_worklist, "caller_on", admin)
    monkeypatch.setattr(worklist_app, "KINDS", [k for k in KINDS if k.row])
    monkeypatch.setattr(worklist_app.capture_review, "visible_to", every_capture)
    monkeypatch.setattr(settings, "read_receipts_enabled", False)


class _Trust:
    """`trust_fields` as a page's read answers it: each decision's origin by the name it
    was read under, `meeting` in the shadow and `document` in the target, by memory id.
    `calls` holds the (namespace, memory id) of each call's rows."""

    def __init__(self) -> None:
        self.calls: list[list[tuple[str, str]]] = []

    async def __call__(self, org: str, rows: Any, **_: Any) -> dict[str, Any]:
        self.calls.append([(str(r["namespace"]), str(r["memory_id"])) for r in rows])
        return {
            str(r["memory_id"]): decision_trust.TrustFields(
                origin="meeting" if is_shadow(str(r["namespace"])) else "document"
            )
            for r in rows
            if r["memory_type"] == "decision"
        }


@pytest.fixture
def trust(monkeypatch: pytest.MonkeyPatch) -> _Trust:
    fake = _Trust()
    monkeypatch.setattr(decision_trust, "trust_fields", fake)
    return fake


def _run(
    monkeypatch: pytest.MonkeyPatch, *rows: str, kind: str = "stale_verification"
) -> tuple[NamespaceWorklistOutput, RecordedCH]:
    """The worklist of `n`'s rows of `kind` over the tables holding `rows`, with every
    statement it sent."""
    ch = RecordedCH(
        ddl("memory"),
        ddl("memory_served_daily"),
        ddl("memory_usage_totals"),
        ddl("memory_records"),
        ddl("decision_sources"),
        *rows,
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    inp = NamespaceWorklistInput(org="o", namespace="n", kinds=[kind])
    return asyncio.run(namespace_worklist.handle_namespace_worklist(inp)), ch


def _by_row(out: NamespaceWorklistOutput) -> dict[tuple[str, str], Any]:
    """The answer's items by (key, origin or kind status): each stored row of a key once."""
    return {
        (i.memory_key, str(i.origin or (i.kind_state and i.kind_state.status))): i
        for i in out.items
    }


def test_a_kept_version_and_the_shared_one_each_take_their_own_trust_fields(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The shared `d1` and the caller's kept version of it, with one id: each item's trust
    fields are read under the name its row is stored in, and the two are read apart, since
    the page's trust read answers by id. Fails when the trust read names every row by the
    target, which serves the kept version the shared row's origin, or reads both in one
    call, where one id's fields serve both."""
    out, _ = _run(monkeypatch, *_VISIBLE, *_HIDDEN)
    d1 = sorted(str(i.origin) for i in out.items if i.memory_key == "d1")
    assert d1 == ["document", "meeting"]
    for call in trust.calls:
        ids = [mid for _ns, mid in call]
        assert len(ids) == len(set(ids)), call
    read = {row for call in trust.calls for row in call}
    assert ("n~derived", _id(1)) in read and ("n", _id(1)) in read
    # No row the caller may not read is passed to the trust read.
    assert all(ns == "n" for ns, mid in read if mid in (_id(4), _id(5)))


def test_a_kept_version_and_the_shared_one_each_take_their_own_kind_state(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The shared hypothesis `h1` is refuted and the caller's kept version of it, with
    the same id and identity, is supported; the shared `h3` is refuted beside a supported
    version only a publication request lets in. Each item takes its own row's state, and
    the requested version lends none, as a read that reports on the namespace reads none.
    Fails when the kind state is read by key and matched by id, where one row's state
    serves both, or when that read lets the requested version in."""
    out, _ = _run(monkeypatch, *_VISIBLE, *_HIDDEN)
    states = sorted(
        (i.memory_key, str(i.kind_state and i.kind_state.status))
        for i in out.items
        if i.memory_type == "hypothesis"
    )
    assert states == [("h1", "refuted"), ("h1", "supported"), ("h3", "refuted")]


def test_each_item_counts_the_served_reads_of_its_own_stored_rows(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The shared `d1` was served once and the caller's kept version of it three times:
    each item counts the reads of the copies of its key stored where its row is. The
    shared `d2`, `d4` and `x3` count none of the reads of the rows beside them that the
    caller may not read, a requested version among them, and neither does the served
    total. Fails when the served reads are summed by key across the target and its
    shadow (`d1` 4 and 4), when the sum lets the requested version in (`d2` 7), or when
    the total sums every read of the target (12, the hidden row's 7 among them, and none
    of the kept version's 3)."""
    out, _ = _run(monkeypatch, *_VISIBLE, *_HIDDEN)
    served = sorted((i.memory_key, str(i.origin), i.served_count) for i in out.items)
    assert [s for s in served if s[0] != "h1" and s[0] != "h3"] == [
        ("d1", "document", 1),
        ("d1", "meeting", 3),
        ("d2", "document", 2),
        ("d4", "document", 1),
        ("x3", "document", 1),
    ]
    assert out.served_total == 8


def test_a_row_the_caller_may_not_read_changes_no_item_count_or_statement(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The worklist with the hidden rows and without them: the same items with the same
    fields and counts, the same served total, and the same statements with the same
    parameters, so nothing in the answer or its cost tells a hidden row is there."""
    without, ch_without = _run(monkeypatch, *_VISIBLE)
    calls_without = list(trust.calls)
    trust.calls.clear()
    held, ch_held = _run(monkeypatch, *_VISIBLE, *_HIDDEN)
    assert held.model_dump(exclude={"computed_at"}) == without.model_dump(exclude={"computed_at"})
    assert [(s, p) for s, p, _ in ch_held.answers] == [(s, p) for s, p, _ in ch_without.answers]
    assert trust.calls == calls_without


def test_a_kept_version_of_a_mined_decision_takes_its_lineage_from_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's kept version of the extractor's decision `d1` is stored in the shadow
    under the shared row's identity and id, and the decision's lineage edge stays under
    `n`, where the extractor mined it. With the real trust read, both items take the
    edge's meeting origin. Fails when the kept version's edges are read under the shadow's
    name, which holds none, so it loses its origin, quote, flags and sources."""
    out, _ = _run(
        monkeypatch,
        _row("d1", 1, agent=EXTRACTOR_AGENT),
        _row("d1", 1, namespace=_SHADOW, label=7, agent=EXTRACTOR_AGENT, kept="ann"),
        _edge(1, "d1"),
    )
    assert [(i.memory_key, i.origin) for i in out.items] == [("d1", "meeting")] * 2


def test_a_kept_version_beside_a_shared_row_the_caller_may_not_read_takes_no_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared row of the extractor's decision `d1` carries a removal the caller does
    not hold, which the caller's kept version of it does not: a later revision of the
    shared row adds its evidence's removals, and a kept version is never revised by it.
    The caller is served the kept version and not the shared row. The kept version takes
    none of the shared row's lineage, and the call answers and sends what it does when no
    shared row is stored: the same items, statements and parameters. Fails when a kept
    version takes its target's lineage whatever the shared row's reach, which serves the
    meeting origin of a row the caller may not read and sends the reads that follow from
    its edges."""
    kept = (
        _row("d1", 1, namespace=_SHADOW, label=7, agent=EXTRACTOR_AGENT, kept="ann"),
        _edge(1, "d1"),
    )
    shared = _row("d1", 1, agent=EXTRACTOR_AGENT, removed=(_REMOVED,))
    hidden, ch_hidden = _run(monkeypatch, shared, *kept)
    missing, ch_missing = _run(monkeypatch, *kept)
    assert [(i.memory_key, i.origin) for i in hidden.items] == [("d1", None)]
    assert hidden.model_dump(exclude={"computed_at"}) == missing.model_dump(exclude={"computed_at"})
    assert [(s, p) for s, p, _ in ch_hidden.answers] == [(s, p) for s, p, _ in ch_missing.answers]


def test_a_labelled_mined_decision_with_no_shared_row_takes_its_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor's decision `d1` is labelled: its one live row is stored in the shadow
    under set 7, and it is no kept version. A listed row carries no label entries, so the
    trust read tells it the shared version by its own head, and it takes the namespace's
    lineage. Fails when every listed shadow row waits for a shared row in the namespace,
    where this decision has none."""
    out, _ = _run(
        monkeypatch,
        _row("d1", 1, namespace=_SHADOW, label=7, agent=EXTRACTOR_AGENT),
        _edge(1, "d1"),
    )
    assert [(i.memory_key, i.origin) for i in out.items] == [("d1", "meeting")]


def test_a_requested_decision_takes_no_trust_field_and_no_degraded_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision proposal only an open publication request lets the caller read waits
    under `proposal`, as the Review queue counts it. The reads beside the ranking report
    on the namespace's rows, so the page's trust read leaves it out: it carries no trust
    field, and the answer no degraded note. Fails when the trust read takes it in, where
    the head read, which reads no requested version, finds none and the answer names
    `decision_trust: review_records_unread`."""
    with degradations.scoped():
        out, _ = _run(
            monkeypatch,
            _row("d2", 4, namespace=_SHADOW, label=9, status="proposed"),
            _record(24, "d2", "mallory", namespace=_SHADOW, label=9),
            kind="proposal",
        )
        noted = degradations.current()
    (item,) = out.items
    assert (item.memory_key, item.memory_id) == ("d2", _id(4))
    fields = decision_trust.declared_trust_fields(type(item))
    assert fields and {f: getattr(item, f) for f in fields} == {
        f: type(item).model_fields[f].default for f in fields
    }
    assert noted == []


@pytest.mark.parametrize(
    ("memory_type", "shared", "asked"),
    [("hypothesis", "refuted", "supported"), ("experiment", "planned", "done")],
)
def test_a_requested_hypothesis_or_experiment_takes_no_kind_state(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust, memory_type: str, shared: str, asked: str
) -> None:
    """The proposed `h3` waits under `proposal` in `n`, beside a version of it only an
    open publication request lets the caller read, which waits there too, as the Review
    queue counts it. The kind-state read reports on the namespace's rows, so it reads no
    head for the requested version, which carries no kind state, while the shared row
    takes its own. Fails when the requested version is passed to the kind-state read."""
    heads = worklist_app.kind_state_heads
    asked_keys: list[tuple[str, ...]] = []

    async def recording(keys: Any) -> Any:
        asked_keys.extend(keys)
        return await heads(keys)

    def tags(status: str) -> list[str]:
        return [f"kind-status:{status}", "kind-status-by:writer"]

    monkeypatch.setattr(worklist_app, "kind_state_heads", recording)
    out, _ = _run(
        monkeypatch,
        _row("h3", 3, memory_type=memory_type, tags=tags(shared), status="proposed"),
        _row(
            "h3",
            3,
            namespace=_SHADOW,
            label=9,
            memory_type=memory_type,
            tags=tags(asked),
            status="proposed",
        ),
        kind="proposal",
    )
    states = sorted(str(i.kind_state and i.kind_state.status) for i in out.items)
    assert states == sorted(["None", shared])
    assert asked_keys == [("o", "n", "bot", "-", "-", "h3")]


def test_a_served_total_that_cannot_be_read_answers_none(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The served total is read apart from the ranking within its own 2 seconds. When it
    fails the worklist still answers: `served_total` is None, `degraded` names it,
    `served_recorded` is true, since whether a read is recorded is not known, and each
    item keeps its own count. Fails when the failure fails the worklist."""

    async def timed_out(*_: Any, **__: Any) -> int:
        raise TimeoutError("TIMEOUT_EXCEEDED")

    monkeypatch.setattr(worklist_app.served, "read_sum", timed_out)
    with degradations.scoped():
        out, _ = _run(monkeypatch, *_VISIBLE)
        noted = degradations.current()
    assert out.served_total is None and out.served_recorded is True
    assert [n.split(" (")[0] for n in noted] == ["namespace.worklist: served_total_unread"]
    assert sum(i.served_count for i in out.items) == 8
