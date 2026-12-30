"""namespace.worklist keys each item by the namespace its row is stored in, on
clickhouse-local against the real tables.

A labelled row is stored in its target's derived shadow (`naming.shadow_of`), and a
person's kept version there shares the shared row's identity and memory id. Each listed
item takes the trust fields (the people of the record stored beside its row among them),
the kind state and the served reads of its own stored row: a kept version and the shared
one beside it each answer their own, and a row the caller may not read (another person's
kept version, a target row under a removal the caller does not hold, a record of a set
the caller does not read) is not listed and moves no other item's field, no count and no
statement. A version only an open publication request lets in is listed by a review kind
alone, and takes no trust field and no kind state.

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
) -> str:
    """A live row of `key` with the id `_id(n)`, stored in `namespace` under the label set
    `label` by `actor`, whose verification names content it no longer holds: a stale
    verification while it is active."""
    entries = "['r1#0']" if label else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, content_sha256, verified_by, "
        "verified_sha256, label_set_id, input_namespaces, reach_removed, tags, updated_at, "
        f"actor) VALUES ('o', '{namespace}', '{agent}', '-', '-', '{key}', '{_id(n)}', "
        f"'{memory_type}', 'v', 1, '{status}', '{_SHA}', 'human:ben', '{_OLD}', {label}, "
        f"{entries}, {list(removed)!r}, {tags or []!r}, '2026-01-01 00:00:00', '{actor}')"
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
    _row("d1", 1, namespace=_SHADOW, label=7),
    _row("h1", 2, memory_type="hypothesis", tags=_REFUTED),
    _row("h1", 2, namespace=_SHADOW, label=7, memory_type="hypothesis", tags=_SUPPORTED),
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
    _row("d4", 5, namespace=_SHADOW, label=8),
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


def test_each_decision_serves_the_people_of_the_record_stored_beside_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared `d1` and the caller's kept version of it share an identity, and each has
    an active record beside it: `ann` under `n`, `kim` in the shadow under set 7, which
    the caller reads. Each item serves the people of the record stored under its own name.
    Fails when the shared row's record read, which takes in the readable records of the
    shadow, lets the kept version's record stand for the shared row's."""
    out, _ = _run(
        monkeypatch,
        _row("d1", 1),
        _row("d1", 1, namespace=_SHADOW, label=7),
        _record(21, "d1", "ann"),
        _record(22, "d1", "kim", namespace=_SHADOW, label=7),
    )
    makers = sorted(i.decision_maker or "" for i in out.items if i.memory_key == "d1")
    assert makers == ["ann", "kim"]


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
        _row("d1", 1, namespace=_SHADOW, label=7, agent=EXTRACTOR_AGENT),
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
    version reads its target's lineage whatever the shared row's reach, which serves the
    meeting origin of a row the caller may not read and reads its edges."""
    kept = (_row("d1", 1, namespace=_SHADOW, label=7, agent=EXTRACTOR_AGENT), _edge(1, "d1"))
    shared = _row("d1", 1, agent=EXTRACTOR_AGENT, removed=(_REMOVED,))
    hidden, ch_hidden = _run(monkeypatch, shared, *kept)
    missing, ch_missing = _run(monkeypatch, *kept)
    assert [(i.memory_key, i.origin) for i in hidden.items] == [("d1", None)]
    assert hidden.model_dump(exclude={"computed_at"}) == missing.model_dump(exclude={"computed_at"})
    assert [(s, p) for s, p, _ in ch_hidden.answers] == [(s, p) for s, p, _ in ch_missing.answers]


def test_a_shared_row_with_no_record_of_its_own_takes_none_from_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared `d1` has no active record of its own; the caller's kept version of it,
    with the same identity, has `kim`'s in the shadow. The shared row serves no people.
    Fails when the shared row's record read takes in the shadow's readable records and
    lets the kept version's stand for the shared row's missing one."""
    out, _ = _run(
        monkeypatch,
        _row("d1", 1),
        _row("d1", 1, namespace=_SHADOW, label=7),
        _record(22, "d1", "kim", namespace=_SHADOW, label=7),
    )
    makers = sorted(i.decision_maker or "" for i in out.items if i.memory_key == "d1")
    assert makers == ["", "kim"]


def test_a_hidden_record_in_the_shadow_serves_no_people(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller's kept version of `d1` in the shadow has no record of a set the caller
    reads; the only active record at its identity there is of set 8, which the caller
    does not read. The kept version serves no people, and the shared row its own. Fails
    when the shadow's records are read under a scope built for the shadow's own name,
    which admits every row of it, so the hidden record's decision maker is served."""
    out, _ = _run(
        monkeypatch,
        _row("d1", 1),
        _row("d1", 1, namespace=_SHADOW, label=7),
        _record(21, "d1", "ann"),
        _record(23, "d1", "mallory", namespace=_SHADOW, label=8),
    )
    makers = sorted(i.decision_maker or "" for i in out.items if i.memory_key == "d1")
    assert makers == ["", "ann"]


def test_a_postgres_record_read_of_a_shadow_judges_its_heads_under_the_targets_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the decision trust read of a row stored in the shadow
    reads the shadow's record heads, and leaves out a head whose writer's memory head
    there is of a set the caller does not read: it judges each under the target's label
    scope, which reads set 7 of the shadow alone. A read with no request behind it (a
    worker) passes no `stored` and keeps every head. Fails when the read of the shadow's
    name judges its heads under a scope built for that name, which leaves out none."""
    from server.core import pg
    from server.memory.store import records

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    asyncio.run(records.active_decision_records("o", _SHADOW, ["d1"], stored=True))
    asyncio.run(records.active_decision_records("o", _SHADOW, ["d1"]))
    (judged, judged_args), (every, every_args) = sent
    # The judged read admits a writer head of the shadow by its set, 7 alone.
    assert "AND NOT EXISTS (SELECT 1 FROM loom.memory_current m" in judged
    assert "label_set_id" in judged and [7] in judged_args
    # The other admits every head of the shadow by its name.
    assert "label_set_id" not in every and [_SHADOW] in every_args


def test_a_requested_version_takes_its_own_record_in_a_read_that_serves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that serves the version of `d2` an open publication request lets the caller
    read (`memory.get`, a search) asks its trust fields as for any row it serves. The
    shadow's records read takes in that version's own record, of set 9, which the caller
    reads through the request alone, with its proposed flag, and the trust read serves its
    decision maker. Another writer's record of set 9 at the key, beside a row of set 9 the
    request does not name, stays out. Fails when the read admits the shadow's readable
    sets alone, which leave set 9 out, so the version serves no people."""
    from server.memory.store import records

    ch = RecordedCH(
        ddl("memory"),
        ddl("memory_records"),
        _row("d2", 4, namespace=_SHADOW, label=9, status="proposed", tags=["decision:proposed"]),
        _record(24, "d2", "lee", namespace=_SHADOW, label=9),
        _row("d2", 8, namespace=_SHADOW, label=9, agent="other"),
        _record(28, "d2", "mallory", namespace=_SHADOW, label=9, agent="other"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    found = asyncio.run(records.active_decision_records("o", _SHADOW, ["d2"], stored=True))
    assert [(r.record_id, r.identity, r.proposed) for r in found] == [
        (_id(24), ("bot", "-", "-"), True)
    ]
    row = {
        "memory_id": _id(4),
        "namespace": _SHADOW,
        "memory_type": "decision",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "d2",
        "source_resource_id": None,
    }
    trust = asyncio.run(decision_trust.trust_fields("o", [row], want=frozenset({"decision_maker"})))
    maker = trust[_id(4)].people.decision_maker
    assert maker is not None and maker.name == "lee"


@pytest.mark.parametrize("row", ["requested", "own"])
def test_a_row_under_a_removal_the_caller_lacks_lends_its_record_nothing(
    monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """The version of `d2` the open publication request names, or the caller's own row of
    set 10 at `d5`, a set read on its own rows alone, carries a removal the caller does not
    hold, so a read of the live heads leaves it out, and the shadow's records read leaves
    its record out with it. Fails when such a record is admitted by its version or its
    writer alone, whatever its row carries."""
    from server.memory.store import records

    key, rows = (
        "d2",
        (
            _row("d2", 4, namespace=_SHADOW, label=9, removed=(_REMOVED,)),
            _record(24, "d2", "lee", namespace=_SHADOW, label=9),
        ),
    )
    if row == "own":
        scope = LabelScope(
            targets=("n",),
            unheld={"n": (_REMOVED,)},
            shadows={_SHADOW: (7,)},
            own_only={_SHADOW: frozenset({10})},
            own_actor="ann",
            loaded={_SHADOW: frozenset({7, 10})},
        )

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return replace(scope, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)
        key, rows = (
            "d5",
            (
                _row("d5", 9, namespace=_SHADOW, label=10, actor="ann", removed=(_REMOVED,)),
                _record(29, "d5", "lee", namespace=_SHADOW, label=10),
            ),
        )
    ch = RecordedCH(ddl("memory"), ddl("memory_records"), *rows)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert asyncio.run(records.active_decision_records("o", _SHADOW, [key], stored=True)) == []
    # The head read ran: the record was left out by its row's removal, not by the plain read.
    assert "SELECT namespace, agent, user_id, session_id, memory_key" in ch.answers[0][0]


@pytest.mark.parametrize("held", ["own_only", "per_item"])
def test_a_record_of_the_callers_own_row_of_a_set_read_on_its_own_rows_is_served(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """The caller reads set 10 of the shadow on the rows it wrote alone: as a set its clamp
    refuses (`own_only`), or as a per-item set under a request that serves its own per-item
    rows (`Rows.OWN`). The shadow's records read takes in the record of the caller's own row
    of set 10 at `d5`, as a read of the live heads lets that row in, and not the record of
    another writer's row of set 10 beside it. Fails when the read admits the shadow's
    readable sets alone, which leave set 10 out: a record has no writer column, so a read of
    the records renders `own` as `none`."""
    from server.core import per_item_scope
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.store import records

    sets = {_SHADOW: frozenset({10})}
    scope = LabelScope(
        targets=("n",),
        shadows={_SHADOW: (7, 10) if held == "per_item" else (7,)},
        own_only=sets if held == "own_only" else {},
        per_item=sets if held == "per_item" else {},
        own_actor="ann",
        loaded={_SHADOW: frozenset({7, 10})},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordedCH(
        ddl("memory"),
        ddl("memory_records"),
        _row("d5", 9, namespace=_SHADOW, label=10, actor="ann"),
        _record(29, "d5", "lee", namespace=_SHADOW, label=10),
        _row("d5", 10, namespace=_SHADOW, label=10, agent="other", actor="zed"),
        _record(30, "d5", "mallory", namespace=_SHADOW, label=10, agent="other"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def read() -> list[records.DecisionRecord]:
        if held == "own_only":
            return await records.active_decision_records("o", _SHADOW, ["d5"], stored=True)
        with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.OWN, own_actor="ann")):
            return await records.active_decision_records("o", _SHADOW, ["d5"], stored=True)

    found = asyncio.run(read())
    assert [(r.record_id, r.identity) for r in found] == [(_id(29), ("bot", "-", "-"))]


# The statement that reads the shadow's live heads beside its records.
_HEAD_READ = "SELECT namespace, agent, user_id, session_id, memory_key, label_set_id"


@pytest.mark.parametrize(
    ("held", "rows", "heads"),
    [
        ("per_item", "admitted", False),
        ("per_item", "own", True),
        ("per_item", "none", False),
        ("requested", "admitted", True),
        ("requested", "own", False),
        ("requested", "none", False),
        ("own_only", "admitted", True),
        ("own_only", "own", True),
        ("own_only", "none", False),
    ],
)
def test_a_shadows_records_read_adds_the_head_read_only_where_it_lets_in_more(
    monkeypatch: pytest.MonkeyPatch, held: str, rows: str, heads: bool
) -> None:
    """The shadow holds set 10 as a per-item set, or as a set read on the caller's own rows
    alone (`own_only`), or the caller holds an open publication request for a version of set
    9 there; it has a writer to bind. The records read adds the read of the live heads only
    under a mode where that read lets in a row the records' own sets leave out: the
    per-item set under `own` alone (under `admitted` the records' sets read it too, and
    under `none` neither read does), the requested version under `admitted` alone, and the
    own-row set under every mode but `none`. Fails when the head read runs whatever the
    mode, which costs a read of `loom.memory` for nothing, or is left out under a mode where
    it lets in a row, whose record is then not served."""
    from server.core import per_item_scope
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.store import records

    sets = {_SHADOW: frozenset({10})}
    scope = LabelScope(
        targets=("n",),
        shadows={_SHADOW: (7, 10) if held == "per_item" else (7,)},
        per_item=sets if held == "per_item" else {},
        own_only=sets if held == "own_only" else {},
        requested={_SHADOW: (_REQUESTED,)} if held == "requested" else {},
        own_actor="ann",
        loaded={_SHADOW: frozenset({7, 9, 10})},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    async def read() -> None:
        with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows(rows), own_actor="ann")):
            await records.active_decision_records("o", _SHADOW, ["d5"], stored=True)

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordedCH(ddl("memory"), ddl("memory_records"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asyncio.run(read())
    ((sql, _, _),) = ch.answers
    assert (_HEAD_READ in sql) == heads


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_records_read_beside_rows_read_without_requested_versions_admits_none(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The caller holds an open publication request for a version of `d2` in the shadow.
    A records read for rows read without such versions (`requested` False: the worklist,
    the review queue) admits no head by its version: on ClickHouse it sends the plain
    statement, with no read of the live heads, and under Postgres it judges no head by
    its memory id, set and content hash. Fails when the read lets in the requested
    versions whatever its caller read, which costs a read of `loom.memory` and matches no
    row the caller lists."""
    from server.core import pg
    from server.memory.store import records

    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return []

    ch = RecordedCH(ddl("memory"), ddl("memory_records"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", fetch)
    for requested in (True, False):
        asyncio.run(
            records.active_decision_records("o", _SHADOW, ["d2"], stored=True, requested=requested)
        )
    by_version = "(m.memory_id, (m.row->>'label_set_id')::numeric, m.content_sha256) IN"
    with_requested, without = sent if authority == "postgres" else [a[0] for a in ch.answers]
    term = by_version if authority == "postgres" else _HEAD_READ
    assert term in with_requested and term not in without


def test_the_worklists_records_read_admits_no_requested_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller holds open publication requests for versions in the shadow, and the
    worklist gives no such version trust fields: its records read of the shadow sends the
    plain statement, with no read of the live heads, and still serves the kept version's
    people. Fails when the worklist's trust read lets in the requested versions, which adds
    a read of `loom.memory` that no listed row can match."""
    out, ch = _run(
        monkeypatch,
        _row("d1", 1),
        _row("d1", 1, namespace=_SHADOW, label=7),
        _record(21, "d1", "ann"),
        _record(22, "d1", "kim", namespace=_SHADOW, label=7),
    )
    assert sorted(i.decision_maker or "" for i in out.items) == ["ann", "kim"]
    reads = [sql for sql, _, _ in ch.answers if "FROM loom.memory_records" in sql]
    assert len(reads) == 2 and not any(_HEAD_READ in sql for sql in reads)


def test_a_postgres_record_read_of_a_shadow_admits_its_requested_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the shadow's records read judges a head by its
    writer's memory head, and admits one whose memory head is a version an open
    publication request lets the caller read, by its memory id, set and content hash, as
    the ClickHouse read does. Fails when the read admits the shadow's readable sets alone,
    so the requested version's record is left out."""
    from uuid import UUID

    from server.core import pg
    from server.memory.store import records

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    asyncio.run(records.active_decision_records("o", _SHADOW, ["d2"], stored=True))
    ((judged, args),) = sent
    assert "(m.memory_id, (m.row->>'label_set_id')::numeric, m.content_sha256) IN" in judged
    assert [UUID(_id(3)), UUID(_id(4))] in args and [_SHA, _SHA] in args


def test_a_postgres_record_read_of_a_shadow_admits_the_callers_own_per_item_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, and a request that serves its own per-item rows
    (`Rows.OWN`), the shadow's records read admits a head whose writer's memory head is the
    caller's own row of per-item set 10, by that head's writer, as the ClickHouse head read
    does. Fails when the read renders the condition for no table, which reads `own` as
    `none`."""
    from server.core import per_item_scope, pg
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.store import records

    scope = LabelScope(
        targets=("n",),
        shadows={_SHADOW: (7, 10)},
        per_item={_SHADOW: frozenset({10})},
        own_actor="ann",
        loaded={_SHADOW: frozenset({7, 10})},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return []

    async def read() -> None:
        with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.OWN, own_actor="ann")):
            await records.active_decision_records("o", _SHADOW, ["d5"], stored=True)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    asyncio.run(read())
    ((judged, args),) = sent
    assert "m.row->>'actor' = $" in judged and "ann" in args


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


# The hash the cited document's head stores now, and the one a stale citation names.
_CURRENT, _STALE = "e" * 64, "f" * 64


def _fact(n: int, cites: str, *, namespace: str = "n", label: int = 0) -> str:
    """The live fact `f<n>` with the id `_id(n)`, graded `cited`, whose one reference names
    `doc1` with the hash `cites`, stored in `namespace` under the label set `label`; a
    shadow row's class is `derived`, a target row's `agent`."""
    entries = "['r1#0']" if label else "[]"
    evidence = (
        '{"citations": [{"kind": "document", "namespace": "", "key": "doc1", '
        f'"doc_sha256": "{cites}"}}]}}'
    )
    source = "derived" if label else "agent"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, content_sha256, grounding, "
        "evidence, label_set_id, input_namespaces, source_class, updated_at) VALUES "
        f"('o', '{namespace}', 'bot', '-', '-', 'f{n}', '{_id(n)}', 'semantic', 'v', 1, "
        f"'active', '{_SHA}', 'cited', '{evidence}', {label}, {entries}, '{source}', "
        "'2026-01-01 00:00:00')"
    )


def test_a_changed_citation_marks_the_stored_row_that_cites_it_and_no_other(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The shared fact `f11` cites `doc1` as it is now, and the caller's kept version of
    it, with the same id, cites an older text; the shared `f12` cites it as it is now,
    beside a version citing the older text that only an open publication request lets in.
    The citing rule judges each row by its own references under the name it is stored in
    and reads no requested version, so only the kept version waits under
    `evidence_changed`. Fails when the citing rule's findings name an id alone, which marks
    the shared `f11` too, or when its reads or the kind let the requested version in,
    which lists `f12` and the requested version."""
    from server.knowledge.app.document_state import HeadState
    from server.memory.app import curator_citing

    async def heads(org: str, namespace: str, keys: Any) -> dict[str, HeadState]:
        return {"doc1": HeadState(1, _CURRENT, False)}

    monkeypatch.setattr(worklist_app, "stale_citing", curator_citing.stale_citing)
    monkeypatch.setattr(curator_citing, "head_states", heads)
    ch = RecordedCH(
        ddl("memory"),
        ddl("memory_served_daily"),
        ddl("memory_usage_totals"),
        ddl("documents"),
        ddl("decision_sources"),
        _fact(11, _CURRENT),
        _fact(11, _STALE, namespace=_SHADOW, label=7),
        _fact(12, _CURRENT),
        # The version `_REQUESTED` names, moved to the id of `f12`.
        _fact(12, _STALE, namespace=_SHADOW, label=9),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(
        label_scope,
        "_loader",
        _requested_also(replace(_REQUESTED, memory_id=_id(12))),
    )
    inp = NamespaceWorklistInput(org="o", namespace="n", kinds=["evidence_changed"])
    out = asyncio.run(namespace_worklist.handle_namespace_worklist(inp))
    assert [(i.memory_key, i.source_class, i.state) for i in out.items] == [
        ("f11", "derived", "source_changed")
    ]
    assert {k.kind: k.total for k in out.kinds}["evidence_changed"] == 1


def test_a_kept_edge_marks_every_stored_row_of_its_id(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust
) -> None:
    """The caller's kept version of `f11` cites an older text of `doc1`, and the shared
    `f11` beside it, with the same id, cites it as it is now but has a kept lineage edge:
    its document is gone. Both wait under `evidence_changed`, the kept version as
    `source_changed` and the shared row as `source_gone`. Fails when the edge's finding is
    dropped because a stored row of its id already has one, which leaves the shared row
    out."""
    from types import SimpleNamespace

    from server.knowledge.app.document_state import HeadState
    from server.memory.app import curator_citing

    async def heads(org: str, namespace: str, keys: Any) -> dict[str, HeadState]:
        return {"doc1": HeadState(1, _CURRENT, False)}

    async def kept_edges(org: str, namespace: str, limit: int, **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_id=_id(11), source_uri="doc0", doc_namespace="n")]

    monkeypatch.setattr(worklist_app, "stale_citing", curator_citing.stale_citing)
    monkeypatch.setattr(curator_citing, "head_states", heads)
    monkeypatch.setattr(curator_citing.decision_sources, "kept_edges", kept_edges)
    ch = RecordedCH(
        ddl("memory"),
        ddl("memory_served_daily"),
        ddl("memory_usage_totals"),
        ddl("documents"),
        _fact(11, _CURRENT),
        _fact(11, _STALE, namespace=_SHADOW, label=7),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    inp = NamespaceWorklistInput(org="o", namespace="n", kinds=["evidence_changed"])
    out = asyncio.run(namespace_worklist.handle_namespace_worklist(inp))
    assert sorted((i.memory_key, i.source_class, i.state) for i in out.items) == [
        ("f11", "agent", "source_gone"),
        ("f11", "derived", "source_changed"),
    ]


def _requested_also(row: RequestedRow) -> Any:
    """A loader whose scope reads set 7 of the shadow and the version `row` names."""
    scope = LabelScope(
        targets=("n",),
        shadows={_SHADOW: (7,)},
        loaded={_SHADOW: frozenset({7, 9})},
        requested={_SHADOW: (row,)},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    return load
